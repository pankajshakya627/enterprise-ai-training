from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import httpx
import mongomock
import pytest
from pydantic import SecretStr
from pymongo.errors import ConnectionFailure
from streamlit.testing.v1 import AppTest

from app.agent_main import create_agent_app
from app.core.config import AgentSettings, get_agent_settings, get_settings
from app.ui import app as ui


@pytest.fixture
def staff_config():
    return AgentSettings(
        _env_file=None,
        agent_principals=[
            {"principal_id": "owner", "token": "o" * 40, "customer_ids": ["NXC-0010"]},
            {
                "principal_id": "reviewer",
                "token": "r" * 40,
                "customer_ids": ["NXC-0010"],
                "can_approve": True,
            },
        ],
    )


@pytest.mark.parametrize(
    "credential,expected",
    [(None, 401), ("bad", 401), ("o" * 40, 200), ("r" * 40, 200), ("t" * 40, 401)],
)
def test_staff_session_verifies_named_identity_without_model_or_bank(
    settings, staff_config, credential, expected
):
    staff_config.agent_validation_token = SecretStr("t" * 40)
    app = create_agent_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_agent_settings] = lambda: staff_config

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent"
        ) as client:
            response = await client.get(
                "/v2/agent/session",
                headers={"Authorization": "Bearer " + credential, "X-Principal-ID": "reviewer"}
                if credential
                else {},
            )
            assert response.status_code == expected
            assert response.headers["cache-control"] == "no-store"
            if expected == 200:
                assert response.json() == {
                    "principal_id": "reviewer" if credential.startswith("r") else "owner",
                    "customer_ids": ["NXC-0010"],
                    "can_approve": credential.startswith("r"),
                }
                assert credential not in response.text
            else:
                assert response.headers["www-authenticate"] == "Bearer"

    asyncio.run(run())


@pytest.fixture
def staff_database(settings, monkeypatch):
    from app.database import staff_credentials

    database = mongomock.MongoClient()[settings.mongodb_db]
    monkeypatch.setattr(staff_credentials, "_database", lambda _: database)
    return database[settings.mongodb_staff_credentials_collection]


def test_staff_migration_is_hashed_idempotent_and_preserves_revocations(
    settings, staff_config, staff_database
):
    from app.database.staff_credentials import load_staff_access, seed_staff_credentials

    assert seed_staff_credentials(settings, staff_config.agent_principals) == 2
    assert seed_staff_credentials(settings, staff_config.agent_principals) == 0
    rows = list(staff_database.find())
    assert len(rows) == 2
    assert all("token" not in row and len(row["token_sha256"]) == 64 for row in rows)
    assert "o" * 40 not in str(rows) and "r" * 40 not in str(rows)
    assert load_staff_access(settings, "o" * 40).principal_id == "owner"
    staff_database.update_one({"principal_id": "owner"}, {"$set": {"enabled": False}})
    assert seed_staff_credentials(settings, staff_config.agent_principals) == 0
    assert load_staff_access(settings, "o" * 40) is None
    assert load_staff_access(settings, "unknown") is None
    foreign = settings.model_copy(update={"institution": "OtherBank"})
    assert load_staff_access(foreign, "r" * 40) is None
    staff_config.agent_principals[0] = staff_config.agent_principals[0].model_copy(
        update={"token": SecretStr("n" * 40)}
    )
    with pytest.raises(ValueError, match="Existing staff identity"):
        seed_staff_credentials(settings, staff_config.agent_principals)
    assert load_staff_access(settings, "n" * 40) is None


@pytest.mark.parametrize("failure", ["revoked", "missing", "outage", "malformed"])
def test_mongo_authority_never_falls_back_to_environment(
    settings, staff_config, staff_database, monkeypatch, failure
):
    from app.database import staff_credentials

    staff_credentials.seed_staff_credentials(settings, staff_config.agent_principals)
    staff_config.agent_auth_source = "mongodb"
    if failure == "revoked":
        staff_database.update_one({"principal_id": "owner"}, {"$set": {"enabled": False}})
    elif failure == "missing":
        staff_database.delete_one({"principal_id": "owner"})
    elif failure == "malformed":
        staff_database.update_one({"principal_id": "owner"}, {"$set": {"customer_ids": None}})
    else:
        broken = Mock()
        broken.__getitem__ = Mock(return_value=broken)
        broken.with_options.return_value = broken
        broken.find_one.side_effect = ConnectionFailure("private diagnostic")
        monkeypatch.setattr(staff_credentials, "_database", lambda _: broken)
    app = create_agent_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_agent_settings] = lambda: staff_config

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent"
        ) as client:
            response = await client.get(
                "/v2/agent/session", headers={"Authorization": "Bearer " + "o" * 40}
            )
            assert response.status_code == (503 if failure in {"outage", "malformed"} else 401)
            assert "private diagnostic" not in response.text

    asyncio.run(run())


@pytest.fixture
def login_screen(monkeypatch):
    calls = []
    reply = {
        "status": 200,
        "body": {"principal_id": "owner", "customer_ids": ["NXC-0010"], "can_approve": False},
    }

    def respond(request):
        calls.append(request)
        if reply.get("network"):
            raise httpx.ConnectError("private diagnostic", request=request)
        return httpx.Response(reply["status"], json=reply["body"])

    with httpx.Client(
        base_url="http://agent.test", transport=httpx.MockTransport(respond)
    ) as client:
        monkeypatch.setattr(ui, "api_client", lambda _: client)
        app = AppTest.from_file(Path("app/streamlit_app.py").resolve()).run()
        yield app, calls, reply


@pytest.mark.parametrize("reviewer", [False, True])
def test_portal_verifies_and_explains_the_credential_then_signs_out(login_screen, reviewer):
    app, calls, reply = login_screen
    assert next(b for b in app.button if b.label == "Sign in").disabled
    assert "AGENT_PRINCIPALS" in str([m.value for m in app.markdown])
    reply["body"]["can_approve"] = reviewer
    app.text_input(key="agent_token").input("o" * 40).run()
    assert not calls
    next(b for b in app.button if b.label == "Sign in").click().run()
    assert not app.exception and not app.error
    assert len(calls) == 1 and calls[0].url.path == "/v2/agent/session"
    assert calls[0].headers["Authorization"] == "Bearer " + "o" * 40
    assert app.session_state["agent_identity"].can_approve is reviewer
    assert "NXC-0010" in str([c.value for c in app.caption])
    assert any("Signed in as owner" in s.value for s in app.success)
    app.text_input(key="agent_run_id").input("00000000-0000-0000-0000-000000000001").run()
    next(b for b in app.button if b.label == "Sign out").click().run()
    assert not app.exception
    assert app.text_input(key="agent_token").value == ""
    assert "agent_identity" not in app.session_state
    assert app.text_input(key="agent_run_id").value == ""
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["bad", "unavailable", "shape", "network"])
def test_portal_errors_do_not_claim_login_or_reflect_private_diagnostics(login_screen, failure):
    app, calls, reply = login_screen
    if failure == "network":
        reply["network"] = True
    else:
        reply.update(
            status={"bad": 401, "unavailable": 503, "shape": 200}[failure],
            body={"detail": "private diagnostic"},
        )
    app.text_input(key="agent_token").input("o" * 40).run()
    next(b for b in app.button if b.label == "Sign in").click().run()
    assert not app.exception and app.error
    assert "private diagnostic" not in str([e.value for e in app.error])
    assert "agent_identity" not in app.session_state
    assert len(calls) == 1


def test_portal_identity_is_invalidated_when_main_credential_changes(login_screen):
    app, calls, _ = login_screen
    app.text_input(key="agent_token").input("o" * 40).run()
    next(b for b in app.button if b.label == "Sign in").click().run()
    app.text_input(key="agent_token").input("r" * 40).run()
    assert "agent_identity" not in app.session_state
    assert not app.success and len(calls) == 1 and not app.exception


def test_mongo_auth_requires_injected_database_settings(staff_config):
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials

    from app.api.auth import get_validation_access

    staff_config.agent_auth_source = "mongodb"
    with pytest.raises(HTTPException) as caught:
        get_validation_access(
            staff_config, HTTPAuthorizationCredentials(scheme="Bearer", credentials="o" * 40)
        )
    assert caught.value.status_code == 503


@pytest.mark.parametrize("empty", [False, True])
def test_staff_import_command_keeps_credentials_out_of_output(
    settings, staff_config, staff_database, monkeypatch, capsys, empty
):
    import runpy

    from app.core import config

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    if empty:
        staff_config.agent_principals = []
    monkeypatch.setattr(config, "get_agent_settings", lambda: staff_config)
    if empty:
        with pytest.raises(ValueError, match="Configure named staff"):
            runpy.run_module("app.manage_staff", run_name="__main__")
    else:
        runpy.run_module("app.manage_staff", run_name="__main__")
        assert staff_database.count_documents({}) == 2
    output = capsys.readouterr().out
    assert "o" * 40 not in output and "r" * 40 not in output


def test_staff_database_outage_has_specific_safe_operator_guidance():
    from app.ui.agent import http_error_message

    message = http_error_message(
        httpx.Response(503, json={"detail": "Staff sign-in is unavailable"})
    )
    assert "staff MongoDB connection" in message


def test_portal_login_survives_workspace_navigation_until_explicit_sign_out(login_screen):
    app, calls, _ = login_screen
    app.text_input(key="agent_token").input("o" * 40).run()
    next(b for b in app.button if b.label == "Sign in").click().run()
    app.radio(key="workspace").set_value("Policy chat").run()
    app.radio(key="workspace").set_value("Agent chat").run()
    assert not app.exception
    assert app.text_input(key="agent_token").value == "o" * 40
    assert app.session_state["agent_identity"].principal_id == "owner"
    assert len(calls) == 1
    next(b for b in app.button if b.label == "Sign out").click().run()
    app.radio(key="workspace").set_value("Policy chat").run()
    app.radio(key="workspace").set_value("Agent chat").run()
    assert app.text_input(key="agent_token").value == ""
    assert "agent_identity" not in app.session_state
    assert len(calls) == 1 and not app.exception
