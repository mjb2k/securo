"""Independent portfolio inputs for code reports and widgets (#2453)."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.workspace import Workspace
from app.plugins.manifest import parse_manifest
from tests.test_report_plugin_goals import PLUGIN, _install_catalog, _install_mock_runner, _manifest


def _portfolio_manifest():
    return _manifest(
        scopes=[{"scope": "assets:read", "purpose": "Portfolio analysis"}],
        reports=[{"key": "portfolio", "name": {"en": "Portfolio"}, "code": True, "inputs": ["assets"]}],
        widgets=[{"key": "ledger", "name": {"en": "Trades"}, "code": True, "inputs": ["asset_transactions"]}],
    )


def test_portfolio_scopes():
    manifest = _portfolio_manifest()
    manifest["api_scopes"] = []
    with pytest.raises(ValidationError, match="input assets needs assets:read"):
        parse_manifest(manifest)
    manifest["contributes"]["reports"][0]["inputs"] = []
    with pytest.raises(ValidationError, match="input asset_transactions needs assets:read"):
        parse_manifest(manifest)
    manifest["api_scopes"] = [{"scope": "assets:write", "purpose": "Manage assets"}]
    manifest["contributes"]["reports"][0]["inputs"] = ["assets", "asset_transactions"]
    parse_manifest(manifest)


async def test_portfolio_inputs(client, auth_headers, session, test_user, test_workspace, monkeypatch):
    _install_catalog(monkeypatch, _portfolio_manifest())
    calls = _install_mock_runner(monkeypatch)
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)).json()
    response = await client.post(
        f"/api/plugins/{PLUGIN}/apply",
        json={"action": "install", "commit": plan["commit"], "token": plan["token"]},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    today = app_today()
    old = today - timedelta(days=1000)
    other = Workspace(name="Other", kind="personal", created_by_user_id=test_user.id, default_currency="BRL")
    wallet = AssetGroup(user_id=test_user.id, workspace_id=test_workspace.id, name="Stocks")
    session.add_all([other, wallet])
    await session.flush()

    def holding(workspace, ticker, **kwargs):
        return Asset(
            id=uuid.uuid4(), workspace_id=workspace.id, user_id=test_user.id, name=ticker, ticker=ticker,
            type="investment", currency="BRL", valuation_method="market_price", **kwargs,
        )

    active = holding(test_workspace, "ABC", group_id=wallet.id, units=Decimal("1.25"), last_price=Decimal("12"))
    sold = holding(test_workspace, "XYZ", sell_date=old, is_archived=True)
    foreign = holding(other, "PRIVATE")
    session.add_all([active, sold, foreign])
    await session.flush()

    def trade(asset, kind, day, **kwargs):
        return AssetTransaction(
            asset_id=asset.id, workspace_id=asset.workspace_id, kind=kind, date=day,
            quantity=0 if kind == "split" else 1, price=0 if kind == "split" else Decimal("2.125"), **kwargs,
        )

    session.add_all([
        trade(sold, "sell", old, fee=Decimal("0.15")),
        trade(sold, "split", old, old_units=1, new_units=2),
        trade(sold, "buy", old - timedelta(days=1)),
        trade(foreign, "buy", today),
    ])
    await session.commit()

    params = {"start_date": today.isoformat(), "end_date": today.isoformat()}
    for route in (f"reports/plugins/{PLUGIN}/portfolio", f"dashboard/plugins/{PLUGIN}/ledger"):
        response = await client.get(f"/api/{route}", params=params, headers=auth_headers)
        assert response.status_code == 200, response.text

    snapshot, history = [call["params"]["data"] for call in calls]
    assert set(snapshot) == {"assets"}
    asset, = snapshot["assets"]
    assert asset["id"] == str(active.id)
    assert asset["group_name"] == "Stocks"
    assert asset["current_value"] == asset["current_value_primary"] == 15.0
    assert asset["units"] == 1.25
    assert "transactions" not in asset
    assert set(history) == {"asset_transactions"}
    trades = history["asset_transactions"]
    assert [row["kind"] for row in trades] == ["buy", "split", "sell"]
    assert all(row["asset_id"] == str(sold.id) and row["ticker"] == "XYZ" for row in trades)
    assert trades[0]["price"] == 2.125
    assert trades[0]["quantity"] == 1.0
    assert (trades[1]["old_units"], trades[1]["new_units"]) == (1, 2)
    assert trades[2]["fee"] == 0.15
