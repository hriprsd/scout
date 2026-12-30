"""Repository map layout: files in, expected lines out."""

import pytest

from scout.card import Card, save_card
from scout.tree import generate_tree

SLUG = "repo-12345678"

# id: ({path: class it defines}, map lines below the title)
LAYOUTS = {
    "src next to tests": (
        {
            "backend/src/app/core.py": "CoreEngine",
            "backend/src/app/worker.py": "Worker",
            "backend/src/billing/invoice.py": "Invoice",
            "backend/tests/test_core.py": "TestCore",
        },
        [
            "backend/ (4 files, 40 lines) - CoreEngine, Worker, Invoice",
            "  app/ (2 files) - CoreEngine, Worker",
            "  billing/ (1 files) - Invoice",
            "  tests/ (1 files)",
        ],
    ),
    "single package in src next to tests": (
        {
            "backend/src/app/core.py": "CoreEngine",
            "backend/tests/test_core.py": "TestCore",
        },
        [
            "backend/ (2 files, 20 lines) - CoreEngine",
            "  app/ (1 files) - CoreEngine",
            "  tests/ (1 files)",
        ],
    ),
    "src without packages next to tests": (
        {
            "backend/manage.py": "Manager",
            "backend/src/engine.py": "Engine",
            "backend/tests/test_engine.py": "TestEngine",
        },
        [
            "backend/ (3 files, 30 lines) - Manager",
            "  src/ (1 files) - Engine",
            "  tests/ (1 files)",
        ],
    ),
    "src and lib next to docs": (
        {
            "web/docs/guide.py": "Guide",
            "web/lib/charts/bar.py": "BarChart",
            "web/src/pages/home.py": "HomePage",
        },
        [
            "web/ (3 files, 30 lines) - BarChart, HomePage",
            "  charts/ (1 files) - BarChart",
            "  pages/ (1 files) - HomePage",
            "  docs/ (1 files) - Guide",
        ],
    ),
    "src/main next to src/test": (
        {
            "src/main/java/shop/Cart.java": "Cart",
            "src/test/java/shop/CartTest.java": "CartTest",
        },
        [
            "src/ (2 files, 20 lines) - Cart",
            "  java/ (1 files) - Cart",
            "  test/ (1 files)",
        ],
    ),
    "only src/main and src/test inside src": (
        {
            "shop/docs/Guide.java": "Guide",
            "shop/src/main/java/Cart.java": "Cart",
            "shop/src/test/java/CartTest.java": "CartTest",
        },
        [
            "shop/ (3 files, 30 lines) - Cart",
            "  docs/ (1 files) - Guide",
            "  src/ (2 files) - Cart",
        ],
    ),
    "src inside a package inside src": (
        {
            "backend/src/app/src/core/engine.py": "Engine",
            "backend/src/app/src/worker.py": "Worker",
            "backend/src/app/tests/test_engine.py": "TestEngine",
            "backend/src/billing/src/invoice.py": "Invoice",
            "backend/tests/test_all.py": "TestAll",
        },
        [
            "backend/ (5 files, 50 lines) - Engine, Worker, Invoice",
            "  app/ (3 files) - Engine, Worker",
            "  billing/ (1 files) - Invoice",
            "  tests/ (1 files)",
        ],
    ),
    "src inside a package inside top-level src": (
        {
            "src/app/src/core/engine.py": "Engine",
            "src/app/tests/test_engine.py": "TestEngine",
            "src/billing/src/invoice.py": "Invoice",
        },
        [
            "src/ (3 files, 30 lines)",
            "  app/ (2 files) - Engine",
            "  billing/ (1 files) - Invoice",
        ],
    ),
    "src listed with its siblings inside a package": (
        {
            "packages/ui/bin/build.py": "Builder",
            "packages/ui/docs/guide.py": "Guide",
            "packages/ui/scripts/release.py": "Release",
            "packages/ui/types/theme.py": "Theme",
            "packages/ui/src/core/button.py": "Button",
            "packages/ui/src/input.py": "Input",
        },
        [
            "packages/ (6 files, 60 lines)",
            "  ui/ (6 files)",
            "    bin/ (1 files) - Builder",
            "    docs/ (1 files) - Guide",
            "    scripts/ (1 files) - Release",
            "    src/ (2 files) - Input, Button",
            "    types/ (1 files) - Theme",
        ],
    ),
    "src named with many siblings inside a package": (
        {f"packages/ui/{d}/{d}.py": f"{d.title()}Thing" for d in (
            "bin", "docs", "forms", "hooks", "icons", "scripts", "types", "src",
        )},
        [
            "packages/ (8 files, 80 lines)",
            "  ui/ (8 files) [bin, docs, forms, hooks, icons, scripts, src, types]",
        ],
    ),
    "names that share a prefix are counted apart": (
        {
            "svc/docs/guide.py": "Guide",
            "svc/src/api/routes.py": "Routes",
            "svc/src/api_v2/core.py": "CoreV2",
            "svc/src/api_v2/routes.py": "RoutesV2",
        },
        [
            "svc/ (4 files, 40 lines) - CoreV2, Routes, RoutesV2",
            "  api/ (1 files) - Routes",
            "  api_v2/ (2 files) - CoreV2, RoutesV2",
            "  docs/ (1 files) - Guide",
        ],
    ),
    "names that share a prefix inside a package": (
        {
            "svc/pay/api/routes.py": "Routes",
            "svc/pay/api_v2/routes.py": "RoutesV2",
            "svc/pay/db/store.py": "Store",
            "svc/pay/jobs/queue.py": "Queue",
        },
        [
            "svc/ (4 files, 40 lines)",
            "  pay/ (4 files)",
            "    api/ (1 files) - Routes",
            "    api_v2/ (1 files) - RoutesV2",
            "    db/ (1 files) - Store",
            "    jobs/ (1 files) - Queue",
        ],
    ),
    # Layouts that were already right
    "only src": (
        {
            "svc/src/app/core.py": "CoreEngine",
            "svc/src/billing/invoice.py": "Invoice",
        },
        [
            "svc/ (2 files, 20 lines) - CoreEngine, Invoice",
            "  app/ (1 files) - CoreEngine",
            "  billing/ (1 files) - Invoice",
        ],
    ),
    "only src with a single package": (
        {
            "svc/setup.py": "Setup",
            "svc/src/app/core.py": "CoreEngine",
        },
        ["svc/ (2 files, 20 lines) - Setup"],
    ),
    "no structural dirs": (
        {
            "svc/app/core.py": "CoreEngine",
            "svc/tests/test_core.py": "TestCore",
        },
        [
            "svc/ (2 files, 20 lines)",
            "  app/ (1 files) - CoreEngine",
            "  tests/ (1 files)",
        ],
    ),
}


@pytest.mark.parametrize("files, expected", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_layout(scout_home, tmp_path, files, expected):
    for rel_path, cls in files.items():
        save_card(SLUG, Card(rel_path=rel_path, language="python", lines=10,
                             source_hash="0", generated_at=0.0, classes=[cls]))
    assert generate_tree(SLUG, str(tmp_path)).splitlines()[2:] == expected
