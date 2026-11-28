"""Pages Réunions : liste, page d'une réunion et corrections du compte rendu.

`GET /reunions` liste les réunions de 30 jours avant à 14 jours après le jour
courant, la plus récente d'abord (specs/08 §4.1). `GET /reunions/{id}` montre
l'en-tête, les sources, la fiche de préparation et le compte rendu (specs/08
§4.2). Les `POST` corrigent un brouillon (résumé, décisions, actions),
confirment ou suppriment un extrait, régénèrent le compte rendu et le valident
(specs/08 §4.3, specs/06 §8). Un compte rendu validé est en lecture seule
(specs/06 §4.3, §8).
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cabinet import clock
from cabinet.agents.journal import record_run
from cabinet.agents.minutes import (
    MinutesAgent,
    ValidationBlocked,
    meeting_source,
    validate_minutes,
)
from cabinet.config import load_settings
from cabinet.db.base import get_session
from cabinet.db.models import (
    ActionItem,
    Decision,
    DocStatus,
    InboxItem,
    InboxStatus,
    Meeting,
    Minutes,
    Transcript,
    TranscriptSource,
)
from cabinet.llm.client import LocalLLM
from cabinet.llm.types import ConfigError, LLMError
from cabinet.services.minutes_render import render_minutes
from cabinet.services.quotes import verify_quote

router = APIRouter()

LIST_PAST_DAYS = 30
LIST_FUTURE_DAYS = 14

_SOURCE_LABELS: dict[TranscriptSource, str] = {
    TranscriptSource.TEAMS: "transcript Teams",
    TranscriptSource.NOTES: "notes",
    TranscriptSource.AUDIO: "transcription audio",
}


@router.get("/reunions")
def meetings_page(request: Request) -> Any:
    """Liste des réunions, de 30 jours avant à 14 jours après (specs/08 §4.1)."""
    with get_session() as session:
        rows = _list_rows(session)
    return request.app.state.templates.TemplateResponse(
        request, "meetings.html", {"rows": rows}
    )


@router.get("/reunions/{meeting_id}")
def meeting_page(request: Request, meeting_id: int) -> Any:
    """Page d'une réunion : en-tête, sources, fiche et compte rendu (specs/08 §4.2)."""
    with get_session() as session:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            return _error(request, 404, "Réunion inconnue.")
        minutes = _current_minutes(session, meeting_id)
        context: dict[str, Any] = {
            "meeting": meeting,
            "date_label": meeting.date.strftime("%d.%m.%Y"),
            "time_label": _time_label(meeting),
            "location": meeting.event.location if meeting.event is not None else "",
            "attendees": list(meeting.event.attendees) if meeting.event is not None else [],
            "series_label": meeting.series.label,
            "sources": _sources(session, meeting_id),
            "prep_note": meeting.prep_note.content_md if meeting.prep_note is not None else "",
            "minutes": minutes,
            "decisions": _decisions_of(session, minutes.id) if minutes is not None else [],
            "actions": _actions_of(session, minutes.id) if minutes is not None else [],
            "is_draft": bool(minutes is not None and minutes.status == DocStatus.BROUILLON),
        }
    return request.app.state.templates.TemplateResponse(
        request, "meeting.html", context | {"message": request.query_params.get("message")}
    )


@router.post("/reunions/{meeting_id}/resume")
def edit_summary(
    request: Request, meeting_id: int, summary: Annotated[str, Form()] = ""
) -> Any:
    """Change le résumé du compte rendu et recalcule le rendu (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        minutes.summary = summary
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/decisions/{decision_id}")
def edit_decision(
    request: Request,
    meeting_id: int,
    decision_id: int,
    text: Annotated[str, Form()] = "",
    quote: Annotated[str, Form()] = "",
) -> Any:
    """Corrige une décision ; un extrait retouché est recontrôlé (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        decision = _decision_or_error(request, session, minutes, decision_id)
        if not isinstance(decision, Decision):
            return decision
        decision.text = text
        _apply_quote(session, meeting_id, "quote", quote, decision)
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/decisions/{decision_id}/confirmer")
def confirm_decision(request: Request, meeting_id: int, decision_id: int) -> Any:
    """Confirme l'extrait d'une décision (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        decision = _decision_or_error(request, session, minutes, decision_id)
        if not isinstance(decision, Decision):
            return decision
        decision.verified = True
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/decisions/{decision_id}/supprimer")
def delete_decision(request: Request, meeting_id: int, decision_id: int) -> Any:
    """Supprime une décision du compte rendu (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        decision = _decision_or_error(request, session, minutes, decision_id)
        if not isinstance(decision, Decision):
            return decision
        session.delete(decision)
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/actions/{action_id}")
def edit_action(
    request: Request,
    meeting_id: int,
    action_id: int,
    description: Annotated[str, Form()] = "",
    owner: Annotated[str, Form()] = "",
    due_date: Annotated[str, Form()] = "",
    quote: Annotated[str, Form()] = "",
) -> Any:
    """Corrige une action ; un extrait retouché est recontrôlé (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        action = _action_or_error(request, session, minutes, action_id)
        if not isinstance(action, ActionItem):
            return action
        try:
            parsed_due = _parse_due(due_date)
        except ValueError:
            return _error(request, 422, "Échéance invalide.")
        action.description = description
        action.owner = owner or None
        action.due_date = parsed_due
        _apply_quote(session, meeting_id, "quote", quote, action)
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/actions/{action_id}/confirmer")
def confirm_action(request: Request, meeting_id: int, action_id: int) -> Any:
    """Confirme l'extrait d'une action (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        action = _action_or_error(request, session, minutes, action_id)
        if not isinstance(action, ActionItem):
            return action
        action.verified = True
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/actions/{action_id}/supprimer")
def delete_action(request: Request, meeting_id: int, action_id: int) -> Any:
    """Supprime une action du compte rendu (specs/06 §8.1)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        action = _action_or_error(request, session, minutes, action_id)
        if not isinstance(action, ActionItem):
            return action
        session.delete(action)
        _rerender(session, minutes)
        session.commit()
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/regenerer")
def regenerate_minutes(request: Request, meeting_id: int) -> Any:
    """Régénère le compte rendu dans `record_run` (specs/06 §4.4)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        try:
            settings = load_settings()
        except ConfigError as error:
            return _error(request, 500, str(error))
        agent = MinutesAgent(
            LocalLLM(settings.llm.base_url, settings.llm.model, settings.llm.timeout_s),
            settings.llm.context_tokens,
        )
        try:
            with record_run(session, "minutes", f"reunion:{meeting_id}"):
                agent.regenerate(session, meeting_id)
        except LLMError as error:
            message = f"La régénération a échoué : {error}."
            return RedirectResponse(
                f"/reunions/{meeting_id}?message={quote(message)}", status_code=303
            )
    return _back(meeting_id)


@router.post("/reunions/{meeting_id}/valider")
def validate_meeting(request: Request, meeting_id: int) -> Any:
    """Valide le compte rendu (specs/06 §8.2)."""
    with get_session() as session:
        minutes = _draft_minutes(request, session, meeting_id)
        if not isinstance(minutes, Minutes):
            return minutes
        try:
            settings = load_settings()
        except ConfigError as error:
            return _error(request, 500, str(error))
        try:
            validate_minutes(
                session,
                minutes.id,
                delete_audio=settings.transcription.delete_audio_after_validation,
            )
        except ValidationBlocked as error:
            return _error(request, 409, str(error))
        session.commit()
    return _back(meeting_id)


def _list_rows(session: Session) -> list[dict[str, Any]]:
    """Les réunions de la fenêtre, la plus récente d'abord (specs/08 §4.1)."""
    today = clock.today()
    meetings = session.scalars(
        select(Meeting)
        .where(Meeting.date >= today - timedelta(days=LIST_PAST_DAYS))
        .where(Meeting.date <= today + timedelta(days=LIST_FUTURE_DAYS))
        .order_by(Meeting.date.desc(), Meeting.id.desc())
    ).all()
    return [_row_view(session, meeting) for meeting in meetings]


def _row_view(session: Session, meeting: Meeting) -> dict[str, Any]:
    """Une ligne de la liste : date, état du compte rendu et de la fiche."""
    minutes = _current_minutes(session, meeting.id)
    return {
        "id": meeting.id,
        "title": meeting.title,
        "date_label": meeting.date.strftime("%d.%m.%Y"),
        "time_label": _time_label(meeting),
        "minutes_state": _minutes_state(minutes),
        "unverified": _unverified_count(session, minutes) if minutes is not None else 0,
        "prep_state": "prête" if meeting.prep_note is not None else "aucune",
    }


def _minutes_state(minutes: Minutes | None) -> str:
    """« aucun », « brouillon » ou « validé » (specs/08 §4.1)."""
    if minutes is None:
        return "aucun"
    return "validé" if minutes.status == DocStatus.VALIDE else "brouillon"


def _time_label(meeting: Meeting) -> str:
    """L'heure de début de l'évènement, ou vide sans évènement ou à la journée."""
    if meeting.event is None or meeting.event.all_day:
        return ""
    return meeting.event.start.strftime("%H:%M")


def _sources(session: Session, meeting_id: int) -> dict[str, list[dict[str, Any]]]:
    """Les sources d'une réunion : transcripts lus et éléments non traités."""
    read = [
        {
            "label": _SOURCE_LABELS[transcript.source],
            "name": Path(transcript.inbox_item.path).name,
            "segments": len(transcript.segments or []),
        }
        for transcript in session.scalars(
            select(Transcript)
            .where(Transcript.meeting_id == meeting_id)
            .order_by(Transcript.id)
        ).all()
    ]
    unread = [
        {"name": Path(item.path).name}
        for item in session.scalars(
            select(InboxItem)
            .where(InboxItem.meeting_id == meeting_id, InboxItem.status != InboxStatus.TRAITE)
            .order_by(InboxItem.id)
        ).all()
    ]
    return {"read": read, "unread": unread}


def _current_minutes(session: Session, meeting_id: int) -> Minutes | None:
    """Le compte rendu de plus grande version d'une réunion (specs/06 §4.4)."""
    return session.scalars(
        select(Minutes)
        .where(Minutes.meeting_id == meeting_id)
        .order_by(Minutes.version.desc())
    ).first()


def _draft_minutes(request: Request, session: Session, meeting_id: int) -> Minutes | Any:
    """Le compte rendu correctible d'une réunion, ou une réponse d'erreur.

    404 si la réunion est inconnue ou sans compte rendu ; 409 s'il est validé.
    """
    meeting = session.get(Meeting, meeting_id)
    if meeting is None:
        return _error(request, 404, "Réunion inconnue.")
    minutes = _current_minutes(session, meeting_id)
    if minutes is None:
        return _error(request, 404, "La réunion n'a pas de compte rendu.")
    if minutes.status == DocStatus.VALIDE:
        return _error(request, 409, "Ce compte rendu est déjà validé.")
    return minutes


def _decision_or_error(
    request: Request, session: Session, minutes: Minutes, decision_id: int
) -> Decision | Any:
    """Une décision du compte rendu, ou une réponse 404."""
    decision = session.get(Decision, decision_id)
    if decision is None or decision.minutes_id != minutes.id:
        return _error(request, 404, "Décision inconnue.")
    return decision


def _action_or_error(
    request: Request, session: Session, minutes: Minutes, action_id: int
) -> ActionItem | Any:
    """Une action du compte rendu, ou une réponse 404."""
    action = session.get(ActionItem, action_id)
    if action is None or action.minutes_id != minutes.id:
        return _error(request, 404, "Action inconnue.")
    return action


def _apply_quote(
    session: Session, meeting_id: int, field: str, quote: str, item: Decision | ActionItem
) -> None:
    """Applique un extrait ; seul un extrait retouché est recontrôlé (specs/06 §8.1)."""
    if quote != getattr(item, field):
        item.verified = verify_quote(quote, meeting_source(session, meeting_id)).found
    setattr(item, field, quote)


def _rerender(session: Session, minutes: Minutes) -> None:
    """Recalcule `content_md` après une correction (specs/06 §4.3, §8)."""
    meeting = session.get(Meeting, minutes.meeting_id)
    decisions = _decisions_of(session, minutes.id)
    actions = _actions_of(session, minutes.id)
    minutes.content_md = render_minutes(
        meeting, minutes, decisions, actions, list(minutes.open_points), minutes.next_meeting
    )


def _decisions_of(session: Session, minutes_id: int) -> list[Decision]:
    """Les décisions d'un compte rendu, par `id` croissant."""
    return list(
        session.scalars(
            select(Decision).where(Decision.minutes_id == minutes_id).order_by(Decision.id)
        ).all()
    )


def _actions_of(session: Session, minutes_id: int) -> list[ActionItem]:
    """Les actions d'un compte rendu, par `id` croissant."""
    return list(
        session.scalars(
            select(ActionItem)
            .where(ActionItem.minutes_id == minutes_id)
            .order_by(ActionItem.id)
        ).all()
    )


def _unverified_count(session: Session, minutes: Minutes) -> int:
    """Décisions et actions du compte rendu dont l'extrait n'est pas vérifié."""
    decisions = (
        session.scalar(
            select(func.count(Decision.id)).where(
                Decision.minutes_id == minutes.id, Decision.verified.is_(False)
            )
        )
        or 0
    )
    actions = (
        session.scalar(
            select(func.count(ActionItem.id)).where(
                ActionItem.minutes_id == minutes.id, ActionItem.verified.is_(False)
            )
        )
        or 0
    )
    return decisions + actions


def _parse_due(raw: str) -> date | None:
    """Une échéance ISO, ou `None` si le champ est vide."""
    return date.fromisoformat(raw) if raw.strip() else None


def _back(meeting_id: int) -> RedirectResponse:
    """Redirige vers la page de la réunion (303)."""
    return RedirectResponse(f"/reunions/{meeting_id}", status_code=303)


def _error(request: Request, code: int, message: str) -> Any:
    """Gabarit d'erreur avec le code et un message en français (specs/08 §1.2)."""
    return request.app.state.templates.TemplateResponse(
        request, "error.html", {"code": code, "message": message}, status_code=code
    )
