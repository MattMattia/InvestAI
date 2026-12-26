"""Unit contract tests and AST inventory guard for L-36 T-6.1.2."""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import pytest

pytestmark = pytest.mark.unit

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_TARGET_MODELS = frozenset(
    {
        "PortfolioModel",
        "HoldingModel",
        "RebalanceOrderModel",
        "RiskAuditSnapshotModel",
        "OrderModel",
        "AuditLogModel",
        "CashMovementModel",
    }
)
_QUERY_FUNCS = frozenset(
    {
        "select",
        "update",
        "delete",
        "insert",
        "get",
        "get_one",
        "query",
        "select_from",
        "join",
        "outerjoin",
        "exists",
        "aliased",
    }
)
# Lazy relationships that reach tenant rows without naming a model.
_TENANT_RELATIONSHIPS = frozenset(
    {"portfolios", "rebalance_orders", "risk_snapshots", "cash_movements"}
)
_TENANT_SQL = re.compile(
    r"\b(?:from|join|update|into)\s+\"?(?:portfolios|holdings|rebalance_orders|risk_audit_snapshots|cash_movements)\b",
    re.IGNORECASE,
)


class Access(NamedTuple):
    """One statement that reaches tenant rows."""

    path: str
    function: str
    target: str
    guarded: bool


# Reviewed inventory from docs/designs/L-36/02-migracion.md Section 5, one entry per statement.
# guarded=False marks a statement that is exempt on purpose: it starts from a portfolio already
# validated by get_user_portfolio_or_404, or it is the global market price update.
_ORDERS = "app/api/v1/endpoints/orders.py"
_ORDER_JOIN = "PortfolioModel+RebalanceOrderModel"
_REVIEWED_ACCESSES: Counter[Access] = Counter(
    [
        Access("app/api/v1/endpoints/holdings.py", "add_or_update_holding", "HoldingModel", False),
        Access("app/api/v1/endpoints/holdings.py", "delete_holding", "HoldingModel", False),
        Access("app/api/v1/endpoints/imports.py", "upload_portfolio_file", "HoldingModel", False),
        Access("app/api/v1/endpoints/ingestion.py", "upload_broker_report", "PortfolioModel", True),
        Access(_ORDERS, "list_orders", "RebalanceOrderModel", False),
        Access(_ORDERS, "list_orders", _ORDER_JOIN, True),
        Access(_ORDERS, "get_order", _ORDER_JOIN, True),
        Access(_ORDERS, "_lock_order_or_404", _ORDER_JOIN, True),
        Access(_ORDERS, "_lock_order_or_404", "RebalanceOrderModel", False),
        Access("app/api/v1/endpoints/portfolios.py", "list_portfolios", "PortfolioModel", True),
        Access(
            "app/api/v1/endpoints/portfolios.py",
            "create_cash_movement",
            "CashMovementModel",
            False,
        ),
        Access(
            "app/api/v1/endpoints/risk.py",
            "list_portfolio_risk_snapshots",
            "RiskAuditSnapshotModel",
            False,
        ),
        Access("app/services/market_price_sync.py", "persist_in_session", "HoldingModel", False),
        Access("app/services/market_price_sync.py", "persist_in_session", "HoldingModel", False),
        Access("app/services/market_price_sync.py", "persist_in_session", "HoldingModel", False),
        Access("app/services/market_price_sync.py", "persist_in_session", "PortfolioModel", False),
        # Reads only tickers, to avoid changing an asset that other users hold
        Access(
            "app/services/portfolio_service.py", "tickers_held_elsewhere", "HoldingModel", False
        ),
        Access(
            "app/services/portfolio_reconciliation_service.py",
            "_load_owned_portfolio",
            "PortfolioModel",
            True,
        ),
        Access(
            "app/services/portfolio_service.py",
            "get_user_portfolio_or_404",
            "PortfolioModel",
            True,
        ),
        Access("scripts/seed_smoke_test.py", "seed_demo_data", "PortfolioModel", True),
        Access("scripts/seed_smoke_test.py", "seed_demo_data", "HoldingModel", False),
    ]
)


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """Map ``import X as Y`` names back to X so renaming an import does not hide a query."""
    return {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }


class _TenantAccessScanner(ast.NodeVisitor):
    """Collect one Access per statement that queries tenant models, relationships or raw SQL."""

    def __init__(self, rel_path: str, tree: ast.AST) -> None:
        self._rel = rel_path
        self._aliases = _import_aliases(tree)
        self._functions: list[str] = []
        self.accesses: Counter[Access] = Counter()

    def _name(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self._aliases.get(node.id, node.id)
        return node.attr if isinstance(node, ast.Attribute) else None

    def _models_in(self, node: ast.AST) -> set[str]:
        return {name for sub in ast.walk(node) if (name := self._name(sub)) in _TARGET_MODELS}

    def visit(self, node: ast.AST) -> None:
        is_function = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        if is_function:
            self._functions.append(node.name)
        if isinstance(node, ast.stmt):
            self._scan_statement(node)
        self.generic_visit(node)
        if is_function:
            self._functions.pop()

    def _scan_statement(self, stmt: ast.stmt) -> None:
        targets: set[str] = set()
        guarded = False
        # Nested statements are visited on their own; only this statement's expressions count.
        pending = [c for c in ast.iter_child_nodes(stmt) if not isinstance(c, ast.stmt)]
        while pending:
            node = pending.pop()
            pending.extend(c for c in ast.iter_child_nodes(node) if not isinstance(c, ast.stmt))
            if isinstance(node, ast.Call):
                called = self._name(node.func)
                guarded = guarded or called == "retail_portfolio_scope"
                if called in _QUERY_FUNCS:
                    for argument in (*node.args, *(kw.value for kw in node.keywords)):
                        targets |= self._models_in(argument)
            elif isinstance(node, ast.Attribute) and node.attr in _TENANT_RELATIONSHIPS:
                targets.add(f".{node.attr}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _TENANT_SQL.search(node.value):
                    targets.add("raw SQL")
        if targets:
            function = self._functions[-1] if self._functions else "<module>"
            self.accesses[Access(self._rel, function, "+".join(sorted(targets)), guarded)] += 1


def _scan_source(rel_path: str, source: str) -> Counter[Access]:
    tree = ast.parse(source, rel_path)
    scanner = _TenantAccessScanner(rel_path, tree)
    scanner.visit(tree)
    return scanner.accesses


def test_organization_models_are_reexported_and_registered() -> None:
    import app.models as models_pkg
    from app.core.database import Base

    for symbol in ("OrganizationModel", "OrgMembershipModel", "OrgRole", "MembershipStatus"):
        assert symbol in models_pkg.__all__
        assert hasattr(models_pkg, symbol)

    assert {"organizations", "org_memberships"} <= set(Base.metadata.tables)
    assert "organization_id" in Base.metadata.tables["portfolios"].columns
    assert "organization_id" in Base.metadata.tables["risk_audit_snapshots"].columns


def test_retail_portfolio_scope_helper_contract() -> None:
    from app.services.portfolio_service import retail_portfolio_scope

    expr = retail_portfolio_scope()
    compiled = str(expr.compile())
    assert "portfolios.organization_id IS NULL" in compiled


def test_ast_inventory_of_tenant_model_queries() -> None:
    """Every statement in app/ and scripts/ that reaches tenant rows matches the reviewed list."""
    discovered: Counter[Access] = Counter()
    for folder in ("app", "scripts"):
        for py_file in sorted((_BACKEND_DIR / folder).rglob("*.py")):
            rel = py_file.relative_to(_BACKEND_DIR).as_posix()
            discovered += _scan_source(rel, py_file.read_text(encoding="utf-8"))

    unreviewed = discovered - _REVIEWED_ACCESSES
    stale = _REVIEWED_ACCESSES - discovered
    assert not unreviewed, f"Unreviewed or unguarded tenant access: {sorted(unreviewed)}"
    assert not stale, f"Reviewed access no longer present: {sorted(stale)}"


@pytest.mark.parametrize(
    "statement",
    [
        "select(PortfolioModel)",
        "db.get(PortfolioModel, 1)",
        "db.get(entity=PortfolioModel, ident=1)",
        "select(func.count()).select_from(RebalanceOrderModel)",
        "select(AssetModel).join(HoldingModel)",
        "select(Renamed)",
        "renamed_select(PortfolioModel)",
        "user.portfolios",
        "text('SELECT * FROM portfolios')",
        "text('delete from holdings')",
    ],
)
def test_ast_inventory_detects_new_access(statement: str) -> None:
    """The scanner reports each known way of reaching tenant rows, as an unguarded access."""
    source = (
        "from app.models import PortfolioModel as Renamed\n"
        "from sqlalchemy import select as renamed_select\n"
        f"async def leak(db, user):\n    return {statement}\n"
    )
    accesses = list(_scan_source("app/new.py", source))
    assert [(a.function, a.guarded) for a in accesses] == [("leak", False)]


def test_ast_inventory_detects_unguarded_query_next_to_a_guarded_one() -> None:
    """The guard counts per statement, so a guarded sibling does not cover a new query."""
    source = (
        "async def reviewed(db):\n"
        "    ok = select(PortfolioModel).where(retail_portfolio_scope())\n"
        "    leak = select(PortfolioModel)\n"
    )
    assert _scan_source("app/x.py", source) == Counter(
        [
            Access("app/x.py", "reviewed", "PortfolioModel", True),
            Access("app/x.py", "reviewed", "PortfolioModel", False),
        ]
    )
