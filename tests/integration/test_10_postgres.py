"""Real PostgreSQL checks beyond the adapter contract suite."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from rootlens.integrations import sqlalchemy_models as models
from rootlens.integrations.sqlalchemy_repository import SqlAlchemyRepository, make_session_factory
from rootlens.models import TimelineEntry
from tests.contract.contracts import T0, incident
from tests.integration.conftest import postgres_connect, reset_contract_schema

pytestmark = pytest.mark.integration


def test_postgres_jsonb_and_foreign_keys_are_real(clean_contract_schema, targets):
    session_factory = make_session_factory(
        targets.contract_url.render_as_string(hide_password=False)
    )
    repo = SqlAlchemyRepository(session_factory)
    inc = incident()
    inc.triage = {"nested": {"value": 1}}
    repo.create_incident(inc)

    with postgres_connect(targets.contract_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'incidents' AND column_name = 'affected_services'"
            )
            assert cursor.fetchone()[0] == "jsonb"

    # PostgreSQL, unlike default SQLite, enforces this FK.
    with pytest.raises(IntegrityError):
        repo.append_timeline(
            TimelineEntry("orphan-timeline", "missing-incident", T0, "event", "should fail")
        )


def test_postgres_connection_recovers_after_backend_termination(targets):
    reset_contract_schema(targets.contract_url)
    session_factory = make_session_factory(
        targets.contract_url.render_as_string(hide_password=False)
    )
    repo = SqlAlchemyRepository(session_factory)
    repo.create_incident(incident())
    assert [i.id for i in repo.list_incidents()] == ["inc-1"]

    with postgres_connect(targets.contract_url) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )

    # pool_pre_ping must replace the terminated pooled connection.
    assert [i.id for i in repo.list_incidents()] == ["inc-1"]


def test_schema_metadata_is_created_by_the_real_adapter(targets):
    reset_contract_schema(targets.contract_url)
    with postgres_connect(targets.contract_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            )
            tables = {row[0] for row in cursor.fetchall()}
    expected = {
        "incidents",
        "telemetry_events",
        "incident_events",
        "incident_timeline",
        "investigations",
        "evidence_items",
        "hypotheses",
        "remediation_plans",
        "remediation_actions",
        "approvals",
        "agent_runs",
        "tool_calls",
        "audit_logs",
    }
    assert expected <= tables
    assert models.Base.metadata.tables
