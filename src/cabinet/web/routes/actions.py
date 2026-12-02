"""Page Actions : suivi des actions et décisions récentes (specs/08 §5).

`GET /actions` liste les actions d'un état donné, issues de comptes rendus
validés, triées par échéance croissante (sans échéance en dernier), avec des
filtres par série, responsable et retard. Sous la liste, la page affiche par
série les décisions des trois dernières réunions validées (specs/08 §5.1).
Les `POST` modifient responsable et échéance, closent ou rouvrent une action ;
ils n'agissent que sur une action d'un compte rendu validé, 409 sinon
(specs/08 §5.2). Le contenu d'une action se fige à la validation, pas son
suivi (specs/08 §10).
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from cabinet import clock
from cabinet.db.base import get_session
from cabinet.db.models import (
    ActionItem,
    ActionStatus,
    Decision,
    DocStatus,
    Meeting,
    Minutes,
    Series,
)

router = APIRouter()


@router.get("/actions")
def actions_page(
    request: Request,
    etat: Annotated[str, Query()] = "ouvert",
    series_id: Annotated[int | None, Query(alias="serie")] = None,
    responsable: Annotated[str | None, Query()] = None,
    retard: Annotated[str | None, Query()] = None,
) -> Any:
    """Actions de l'état demandé et décisions récentes par série (specs/08 §5.1)."""
    status = ActionStatus.FAIT if etat == "fait" else ActionStatus.OUVERT
    with get_session() as session:
        context = _page_context(session, status, series_id, responsable, retard)
    return request.app.state.templates.TemplateResponse(request, "actions.html", context)


@router.post("/actions/{action_id}")
def update_action(
    request: Request,
    action_id: int,
    owner: Annotated[str, Form()] = "",
    due_date: Annotated[str, Form()] = "",
) -> Any:
    """Modifie responsable et échéance d'une action (specs/08 §5.2)."""
    with get_session() as session:
        action = _tracked_action(request, session, action_id)
        if not isinstance(action, ActionItem):
            return action
        try:
            parsed_due = _parse_due(due_date)
        except ValueError:
            return _error(request, 422, "Échéance invalide.")
        action.owner = owner or None
        action.due_date = parsed_due
        session.commit()
    return _back()


@router.post("/actions/{action_id}/clore")
def close_action(request: Request, action_id: int) -> Any:
    """Passe l'action à `fait` (specs/08 §5.2)."""
    return _set_status(request, action_id, ActionStatus.FAIT)


@router.post("/actions/{action_id}/rouvrir")
def reopen_action(request: Request, action_id: int) -> Any:
    """Remet l'action à `ouvert` (specs/08 §5.2)."""
    return _set_status(request, action_id, ActionStatus.OUVERT)


def _page_context(
    session: Session,
    status: ActionStatus,
    series_id: int | None,
    responsable: str | None,
    retard: str | None,
) -> dict[str, Any]:
    """Contenu de la page : actions filtrées, décisions récentes et filtres."""
    series = list(session.scalars(select(Series).order_by(Series.id)).all())
    return {
        "actions": _action_views(session, status, series_id, responsable, bool(retard)),
        "sections": _decision_sections(session, series),
        "series_options": [{"id": row.id, "label": row.label} for row in series],
        "etat": status.value,
        "serie": series_id,
        "responsable": responsable or "",
        "retard": bool(retard),
    }


def _action_views(
    session: Session,
    status: ActionStatus,
    series_id: int | None,
    owner: str | None,
    overdue: bool,
) -> list[dict[str, Any]]:
    """Actions de l'état donné, issues de comptes rendus validés (specs/08 §5.1)."""
    query = (
        select(ActionItem)
        .join(Minutes, ActionItem.minutes_id == Minutes.id)
        .where(ActionItem.status == status, Minutes.status == DocStatus.VALIDE)
    )
    if series_id is not None:
        query = (
            query.join(Meeting, ActionItem.meeting_id == Meeting.id)
            .where(Meeting.series_id == series_id)
        )
    if owner:
        query = query.where(ActionItem.owner == owner)
    if overdue:
        query = query.where(ActionItem.due_date < clock.today())
    rows = session.scalars(
        query.order_by(
            case((ActionItem.due_date.is_(None), 1), else_=0),
            ActionItem.due_date.asc(),
            ActionItem.id,
        )
    ).all()
    return [_action_view(action) for action in rows]


def _action_view(action: ActionItem) -> dict[str, Any]:
    """Une action pour le gabarit : libellés d'affichage et valeurs des champs."""
    return {
        "id": action.id,
        "description": action.description,
        "owner_label": action.owner or "non précisé",
        "due_label": action.due_date.strftime("%d.%m.%Y") if action.due_date else "non précisée",
        "owner_value": action.owner or "",
        "due_value": action.due_date.isoformat() if action.due_date else "",
    }


def _decision_sections(session: Session, series_rows: list[Series]) -> list[dict[str, Any]]:
    """Par série, décisions des trois dernières réunions validées (specs/08 §5.1)."""
    sections: list[dict[str, Any]] = []
    for series in series_rows:
        meetings = _recent_validated_meetings(session, series.id)
        if not meetings:
            continue
        sections.append({"label": series.label, "meetings": meetings})
    return sections


def _recent_validated_meetings(session: Session, series_id: int) -> list[dict[str, Any]]:
    """Trois dernières réunions de la série dont le compte rendu courant est validé."""
    latest_version = (
        select(func.max(Minutes.version))
        .where(Minutes.meeting_id == Meeting.id)
        .correlate(Meeting)
        .scalar_subquery()
    )
    rows = session.execute(
        select(Meeting, Minutes)
        .join(Minutes, Minutes.meeting_id == Meeting.id)
        .where(
            Meeting.series_id == series_id,
            Minutes.version == latest_version,
            Minutes.status == DocStatus.VALIDE,
        )
        .order_by(Meeting.date.desc(), Meeting.id.desc())
        .limit(3)
    ).all()
    return [
        {
            "id": meeting.id,
            "title": meeting.title,
            "date_label": meeting.date.strftime("%d.%m.%Y"),
            "decisions": [decision.text for decision in _decisions_of(session, minutes.id)],
        }
        for meeting, minutes in rows
    ]


def _decisions_of(session: Session, minutes_id: int) -> list[Decision]:
    """Les décisions d'un compte rendu, par `id` croissant."""
    return list(
        session.scalars(
            select(Decision).where(Decision.minutes_id == minutes_id).order_by(Decision.id)
        ).all()
    )


def _tracked_action(request: Request, session: Session, action_id: int) -> ActionItem | Any:
    """Une action de compte rendu validé, ou une réponse 404/409 (specs/08 §5.2)."""
    action = session.get(ActionItem, action_id)
    if action is None:
        return _error(request, 404, "Action inconnue.")
    minutes = session.get(Minutes, action.minutes_id)
    if minutes is None or minutes.status != DocStatus.VALIDE:
        return _error(request, 409, "Cette action vient d'un compte rendu non validé.")
    return action


def _set_status(request: Request, action_id: int, status: ActionStatus) -> Any:
    """Change l'état d'une action puis redirige (specs/08 §5.2)."""
    with get_session() as session:
        action = _tracked_action(request, session, action_id)
        if not isinstance(action, ActionItem):
            return action
        action.status = status
        session.commit()
    return _back()


def _parse_due(raw: str) -> date | None:
    """Une échéance ISO, ou `None` si le champ est vide."""
    return date.fromisoformat(raw) if raw.strip() else None


def _back() -> RedirectResponse:
    """Redirige vers la page Actions (303)."""
    return RedirectResponse("/actions", status_code=303)


def _error(request: Request, code: int, message: str) -> Any:
    """Gabarit d'erreur avec le code et un message en français (specs/08 §1.2)."""
    return request.app.state.templates.TemplateResponse(
        request, "error.html", {"code": code, "message": message}, status_code=code
    )
