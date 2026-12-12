"""
Unit tests for Phase 1 Error Visibility:
Verifies that metadata introspection failures in AgentMetadataEngine return structured error
dictionaries and that main.py reports these failures to the backend heartbeat endpoint.
"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3].parent
API_DIR = REPO_ROOT / "apps" / "api"
AGENT_DIR = REPO_ROOT / "apps" / "agent"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import main as agent_main
from metadata_engine import AgentMetadataEngine


def test_introspect_database_placeholder_url_returns_structured_error():
    """Verifies that an unfilled credential placeholder returns a structured error dict."""
    res = AgentMetadataEngine.introspect_database(
        "src_postgres", "postgresql://postgres:<PASSWORD>@localhost:5432/mydb"
    )
    assert res is not None
    assert res.get("__introspection_error__") is True
    assert res.get("identifier") == "src_postgres"
    assert "placeholder" in res.get("error_message", "").lower()


def test_introspect_database_connection_failure_returns_structured_error():
    """Verifies that SQLAlchemy connection exception returns a structured error dict instead of None."""
    with patch("metadata_engine.create_engine") as mock_create_engine:
        mock_create_engine.side_effect = Exception("password authentication failed for user 'postgres'")
        res = AgentMetadataEngine.introspect_database(
            "src_postgres", "postgresql://postgres:wrong_pass@127.0.0.1:5432/mydb"
        )
        assert res is not None
        assert res.get("__introspection_error__") is True
        assert res.get("identifier") == "src_postgres"
        assert "password authentication failed" in res.get("error_message", "")


def test_introspect_mongodb_failure_returns_structured_error():
    """Verifies that MongoDB introspection failure returns a structured error dict instead of None."""
    with patch("metadata_engine.AgentMetadataEngine._introspect_mongodb") as mock_mongo:
        mock_mongo.return_value = {
            "__introspection_error__": True,
            "identifier": "mongo_src",
            "error_message": "ServerSelectionTimeoutError: connection refused on 127.0.0.1:27017",
        }
        res = AgentMetadataEngine.introspect_database(
            "mongo_src", "mongodb://localhost:27017/analytics"
        )
        assert res is not None
        assert res.get("__introspection_error__") is True
        assert res.get("identifier") == "mongo_src"
        assert "ServerSelectionTimeoutError" in res.get("error_message", "")


def test_report_datasource_error_transmits_heartbeat_payload():
    """Verifies that _report_datasource_error posts the expected degraded health payload."""
    with patch("urllib.request.urlopen") as mock_urlopen:
        agent_main._report_datasource_error(
            backend_url="http://testbackend:8000",
            agent_token="ag_test_token_123",
            identifier="postgres_db",
            error_message="Connection timed out reaching host",
            error_type="IntrospectionError",
        )
        assert mock_urlopen.called
        req = mock_urlopen.call_args[0][0]
        assert req.get_full_url() == "http://testbackend:8000/api/v1/agents/heartbeat"
        assert req.headers.get("X-agent-token") == "ag_test_token_123"
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["status"] == "degraded"
        assert len(payload["data_sources"]) == 1
        ds = payload["data_sources"][0]
        assert ds["identifier"] == "postgres_db"
        assert ds["is_healthy"] is False
        assert ds["error_type"] == "IntrospectionError"
        assert "Connection timed out" in ds["error_message"]


def test_sync_metadata_snapshots_handles_introspection_error():
    """Verifies that sync_metadata_snapshots catches __introspection_error__ and delegates to _report_datasource_error."""
    fake_env = {
        "SRC_POSTGRES_URL": "postgresql://postgres:secret@localhost:5432/db",
    }
    with patch.dict(os.environ, fake_env, clear=True), \
         patch("metadata_engine.AgentMetadataEngine.introspect_database") as mock_introspect, \
         patch("main._report_datasource_error") as mock_report:
        
        mock_introspect.return_value = {
            "__introspection_error__": True,
            "identifier": "postgres",
            "error_message": "Database 'db' does not exist",
        }

        agent_main.sync_metadata_snapshots("http://testbackend:8000", "test_token")

        assert mock_report.called
        assert mock_report.call_args[1]["identifier"] == "postgres"
        assert mock_report.call_args[1]["error_message"] == "Database 'db' does not exist"
        assert mock_report.call_args[1]["error_type"] == "IntrospectionError"


def test_auto_register_agent_preserves_http_login_failure_reason():
    """Verifies that HTTPError with JSON detail during login sets _AUTO_REG_FAIL_REASON."""
    import io
    import urllib.error

    fake_env = {
        "USER_EMAIL": "test@example.com",
        "USER_PASSWORD": "wrong_password",
    }
    error_body = json.dumps({"detail": "Incorrect email or password"}).encode("utf-8")
    http_err = urllib.error.HTTPError(
        url="http://testbackend:8000/api/v1/auth/login",
        code=401,
        msg="Unauthorized",
        hdrs={},
        fp=io.BytesIO(error_body),
    )

    with patch.dict(os.environ, fake_env, clear=True), \
         patch("urllib.request.urlopen", side_effect=http_err):
        
        token = agent_main.auto_register_agent("http://testbackend:8000")
        assert token is None
        assert os.environ.get("_AUTO_REG_FAIL_REASON") == "Incorrect email or password"


def test_auto_register_agent_preserves_generic_exception_reason():
    """Verifies that network exception during login sets _AUTO_REG_FAIL_REASON."""
    fake_env = {
        "USER_EMAIL": "test@example.com",
        "USER_PASSWORD": "password123",
    }

    with patch.dict(os.environ, fake_env, clear=True), \
         patch("urllib.request.urlopen", side_effect=Exception("Connection refused")):
        
        token = agent_main.auto_register_agent("http://testbackend:8000")
        assert token is None
        assert "Connection refused" in os.environ.get("_AUTO_REG_FAIL_REASON", "")

