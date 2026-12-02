"""Tests unitaires de la page Actions et du suivi des actions (V2-07).

Complètent les tests de contrat (`tests/contrats/test_v2_07_actions.py`) sur
les cas qu'ils ne couvrent pas : redirections des `POST`, échéance illisible
en 422, identifiants inconnus en 404, boutons Clore/Rouvrir selon l'état
affiché, série inconnue ou non entière, libellés « non précisé », section des
décisions (versions du compte rendu, séries sans réunion validée, indépendance
aux filtres). Chaque test travaille dans un répertoire de données temporaire
(`CABINET_HOME`, fixé par `conftest.py`).
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from cabinet.db.base import get_session, init_db
from cabinet.db.models import (
    ActionItem,
    ActionStatus,
    Decision,
    DocStatus,
    Meeting,
    Minutes,
    Series,
)
from cabinet.services.series import series_key
from cabinet.web.app import create_app

ZURICH = ZoneInfo("Europe/Zurich")
MAINTENANT = datetime(2026, 11, 24, 10, 0, tzinfo=ZURICH)


@pytest.fixture
def set_date(monkeypatch: pytest.MonkeyPatch):
    def fixer(value: datetime) -> None:
        monkeypatch.setattr("cabinet.clock.now", lambda: value)

    return fixer


@pytest.fixture(autouse=True)
def fixed_now(set_date):
    """Mardi 24.11.2026 à 10 h, comme les tests de contrat du ticket."""
    set_date(MAINTENANT)


def add_series(session: Session, label: str) -> Series:
    series = session.scalar(select(Series).where(Series.key == series_key(label)))
    if series is None:
        series = Series(key=series_key(label), label=label)
        session.add(series)
        session.flush()
    return series


def add_meeting(session: Session, day: date, title: str) -> Meeting:
    series = add_series(session, title)
    meeting = Meeting(series_id=series.id, title=title, date=day)
    session.add(meeting)
    session.commit()
    return meeting


def add_minutes(
    session: Session,
    meeting_id: int,
    version: int = 1,
    status: DocStatus = DocStatus.VALIDE,
) -> Minutes:
    minutes = Minutes(
        meeting_id=meeting_id,
        version=version,
        content_md="",
        summary="Résumé.",
        open_points=[],
        next_meeting=None,
        status=status,
        created_at=MAINTENANT,
    )
    session.add(minutes)
    session.commit()
    return minutes


def add_action(
    session: Session,
    meeting_id: int,
    minutes_id: int,
    description: str,
    owner: str | None = None,
    due_date: date | None = None,
    status: ActionStatus = ActionStatus.OUVERT,
) -> ActionItem:
    action = ActionItem(
        meeting_id=meeting_id,
        minutes_id=minutes_id,
        description=description,
        owner=owner,
        due_date=due_date,
        quote="extrait de la source",
        verified=True,
        status=status,
    )
    session.add(action)
    session.commit()
    return action


def add_decision(session: Session, meeting_id: int, minutes_id: int, text: str) -> Decision:
    decision = Decision(meeting_id=meeting_id, minutes_id=minutes_id, text=text, quote="extrait")
    session.add(decision)
    session.commit()
    return decision


def get_action(session: Session, action_id: int) -> ActionItem | None:
    return session.get(ActionItem, action_id)


# --- Modification de responsable et d'échéance --------------------------------


def test_update_action_redirects_to_actions_page() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            action = add_action(
                session,
                meeting.id,
                minutes.id,
                "Mettre à jour le budget",
                due_date=date(2026, 11, 30),
            )
        response = client.post(
            f"/actions/{action.id}",
            data={"owner": "Bruno Keller", "due_date": "2026-12-15"},
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/actions"


def test_update_action_keeps_description_quote_and_status() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            action = add_action(
                session, meeting.id, minutes.id, "Mettre à jour le budget", owner="Alice Martin"
            )
        client.post(
            f"/actions/{action.id}",
            data={"owner": "Chloé Favre", "due_date": ""},
            follow_redirects=False,
        )
    with get_session() as session:
        saved = get_action(session, action.id)
    assert saved is not None
    assert saved.description == "Mettre à jour le budget"
    assert saved.quote == "extrait de la source"
    assert saved.status == ActionStatus.OUVERT
    assert saved.owner == "Chloé Favre"
    assert saved.due_date is None


def test_update_action_with_unreadable_due_date_is_422() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            action = add_action(
                session, meeting.id, minutes.id, "Mettre à jour le budget", owner="Alice Martin"
            )
        response = client.post(
            f"/actions/{action.id}",
            data={"owner": "Bruno Keller", "due_date": "24/12/2026"},
            follow_redirects=False,
        )
    assert response.status_code == 422
    with get_session() as session:
        saved = get_action(session, action.id)
    assert saved is not None
    assert saved.owner == "Alice Martin"
    assert saved.due_date is None


def test_update_unknown_action_is_404() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/actions/999", data={"owner": "Alice Martin"}, follow_redirects=False
        )
    assert response.status_code == 404


# --- Clore et rouvrir ----------------------------------------------------------


def test_close_and_reopen_redirect_to_actions_page() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            action = add_action(session, meeting.id, minutes.id, "Mettre à jour le budget")
        closed = client.post(f"/actions/{action.id}/clore", follow_redirects=False)
        reopened = client.post(f"/actions/{action.id}/rouvrir", follow_redirects=False)
    assert closed.status_code == 303
    assert closed.headers["location"] == "/actions"
    assert reopened.status_code == 303
    assert reopened.headers["location"] == "/actions"


def test_close_and_reopen_unknown_action_are_404() -> None:
    with TestClient(create_app()) as client:
        closed = client.post("/actions/999/clore", follow_redirects=False)
        reopened = client.post("/actions/999/rouvrir", follow_redirects=False)
    assert closed.status_code == 404
    assert reopened.status_code == 404


# --- Boutons de la page ---------------------------------------------------------


def test_open_page_shows_close_button_not_reopen() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            action = add_action(session, meeting.id, minutes.id, "Mettre à jour le budget")
        response = client.get("/actions")
    assert f'action="/actions/{action.id}/clore"' in response.text
    assert f'action="/actions/{action.id}/rouvrir"' not in response.text


def test_done_page_shows_reopen_button_not_close() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            action = add_action(
                session, meeting.id, minutes.id, "Archiver les dossiers", status=ActionStatus.FAIT
            )
        response = client.get("/actions?etat=fait")
    assert f'action="/actions/{action.id}/rouvrir"' in response.text
    assert f'action="/actions/{action.id}/clore"' not in response.text


def test_page_shows_placeholders_for_missing_owner_and_due_date() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            add_action(session, meeting.id, minutes.id, "Relire la convention")
        response = client.get("/actions")
    assert "Responsable : non précisé" in response.text
    # Le gabarit coupe la ligne entre « Échéance : » et sa valeur.
    assert "non précisée" in response.text


def test_filter_form_keeps_selected_values() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            add_action(
                session, meeting.id, minutes.id, "Mettre à jour le budget", owner="Alice Martin"
            )
        response = client.get("/actions?serie=1&responsable=Alice Martin&retard=1")
    assert f'<option value="{meeting.series_id}" selected' in response.text
    assert 'value="Alice Martin"' in response.text
    assert 'name="retard" value="1" checked' in response.text


# --- Filtres : cas limites -------------------------------------------------------


def test_unknown_series_id_shows_empty_list() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            add_action(session, meeting.id, minutes.id, "Mettre à jour le budget")
        response = client.get("/actions?serie=999")
    assert response.status_code == 200
    assert "Aucune action à afficher." in response.text


def test_non_integer_series_id_is_422() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/actions?serie=abc")
    assert response.status_code == 422


def test_responsable_without_match_shows_empty_list() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            meeting = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, meeting.id)
            add_action(
                session, meeting.id, minutes.id, "Mettre à jour le budget", owner="Alice Martin"
            )
        response = client.get("/actions?responsable=Inconnu")
    assert response.status_code == 200
    assert "Aucune action à afficher." in response.text


# --- Section des décisions récentes ----------------------------------------------


def test_decisions_section_omits_series_without_validated_meeting() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            comite = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, comite.id)
            add_decision(session, comite.id, minutes.id, "Budget validé")
            atelier = add_meeting(session, date(2026, 11, 19), "Atelier budget")
            add_minutes(session, atelier.id, status=DocStatus.BROUILLON)
        response = client.get("/actions")
    assert "Comité de pilotage" in response.text
    assert "Budget validé" in response.text
    # Le libellé de la série reste dans le filtre ; c'est le lien vers la
    # réunion, propre à la section des décisions, qui doit manquer.
    assert f'<a href="/reunions/{atelier.id}">' not in response.text


def test_decisions_use_the_current_minutes_version() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            comite = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            first = add_minutes(session, comite.id, version=1)
            add_decision(session, comite.id, first.id, "Décision de la version une")
            add_minutes(session, comite.id, version=2, status=DocStatus.BROUILLON)
            atelier = add_meeting(session, date(2026, 11, 19), "Atelier budget")
            add_minutes(session, atelier.id, version=1, status=DocStatus.BROUILLON)
            second = add_minutes(session, atelier.id, version=2)
            add_decision(session, atelier.id, second.id, "Décision de la version deux")
        response = client.get("/actions")
    assert "Décision de la version une" not in response.text
    assert "Décision de la version deux" in response.text


def test_decisions_section_is_independent_of_filters() -> None:
    with TestClient(create_app()) as client:
        with get_session() as session:
            comite = add_meeting(session, date(2026, 11, 20), "Comité de pilotage")
            minutes = add_minutes(session, comite.id)
            add_decision(session, comite.id, minutes.id, "Budget validé")
            atelier = add_meeting(session, date(2026, 11, 19), "Atelier budget")
            other = add_minutes(session, atelier.id)
            add_action(
                session, atelier.id, other.id, "Préparer la démonstration", owner="Alice Martin"
            )
        response = client.get("/actions?serie=2&responsable=Alice Martin")
    assert "Comité de pilotage" in response.text
    assert "Budget validé" in response.text


def test_empty_database_shows_no_actions_and_no_decisions() -> None:
    init_db()
    with TestClient(create_app()) as client:
        response = client.get("/actions")
    assert response.status_code == 200
    assert "Aucune action à afficher." in response.text
    assert "Aucune réunion validée pour l'instant." in response.text
