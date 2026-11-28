"""Agent `minutes` : extraction structurée du compte rendu d'une réunion (specs/06 §4).

L'agent traite les réunions qui ont au moins un `transcript` et aucun
`minutes`, par date puis par `id`. Pour chacune, il envoie la source au
modèle local entre balises `<source>` et crée, dans une seule transaction, le
compte rendu `version` 1 (état `brouillon`) et ses décisions et actions
(`status` `ouvert`). Après l'extraction, chaque extrait est contrôlé contre
la source sans modèle et `verified` porte le résultat (specs/06 §5) ;
`content_md` reçoit le rendu Markdown de `render_minutes` (specs/06 §4.3,
§7).

`regenerate` refait l'extraction sur un compte rendu `brouillon`, remplace
les décisions et actions des versions non validées et crée la version
suivante ; un compte rendu `valide` ne se régénère pas (specs/06 §4.4).

`validate_minutes` valide un compte rendu `brouillon` dont tous les extraits
sont vérifiés : nouveau rendu, état `valide`, export dans `brouillons/`,
brouillon de message `envoi_cr` et purge des audios selon le réglage
(specs/06 §8.2).
"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from cabinet import clock
from cabinet.agents.base import AgentOutcome
from cabinet.agents.transcription import purge_audio
from cabinet.config import paths
from cabinet.db.models import (
    ActionItem,
    Decision,
    DocStatus,
    DraftKind,
    Meeting,
    Minutes,
    Transcript,
    TranscriptSource,
)
from cabinet.llm.prompts.minutes import (
    ActionOut,
    DecisionOut,
    MinutesOut,
    build_minutes_messages,
)
from cabinet.llm.types import LLMError
from cabinet.ports.llm import LLM
from cabinet.services.drafts import create_draft
from cabinet.services.minutes_render import render_minutes
from cabinet.services.quotes import verify_quote

_SUMMARY_MAX_WORDS = 120
_QUOTE_MAX_CHARS = 200

_SOURCE_LABELS: dict[TranscriptSource, str] = {
    TranscriptSource.TEAMS: "transcript Teams",
    TranscriptSource.NOTES: "notes",
    TranscriptSource.AUDIO: "transcription audio",
}


class ValidationBlocked(Exception):
    """Un compte rendu validé ne se régénère pas (specs/06 §4.4, étape 1)."""


class MinutesAgent:
    """Extrait le compte rendu des réunions qui n'en ont pas encore."""

    name = "minutes"

    def __init__(self, llm: LLM, context_tokens: int = 64000) -> None:
        self._llm = llm
        # Réservé au morcellement des sources longues (V2-09, specs/06 §6).
        self._context_tokens = context_tokens

    def run(self, session: Session) -> AgentOutcome:
        """Un passage : chaque réunion éligible est extraite, sans arrêt sur erreur."""
        outcome = AgentOutcome()
        for meeting in _eligible_meetings(session):
            self._process_meeting(session, meeting, outcome)
        return outcome

    def regenerate(self, session: Session, meeting_id: int) -> Minutes:
        """La version suivante du compte rendu d'une réunion (specs/06 §4.4).

        Les décisions et actions des versions non validées sont remplacées ;
        une `LLMError` remonte à l'appelant sans rien modifier.
        """
        current = _current_minutes(session, meeting_id)
        if current is None:
            raise ValueError("La réunion n'a pas de compte rendu à régénérer.")
        if current.status == DocStatus.VALIDE:
            raise ValidationBlocked("Un compte rendu validé ne se régénère pas.")
        meeting = session.get(Meeting, meeting_id)
        source = meeting_source(session, meeting_id)
        result = self._llm.complete(
            build_minutes_messages(meeting.title, meeting.date, source), schema=MinutesOut
        )
        _apply_limits(result.parsed)
        _delete_unvalidated_items(session, meeting_id)
        return _create_minutes(session, meeting_id, current.version + 1, result.parsed, source)

    def _process_meeting(self, session: Session, meeting: Meeting, outcome: AgentOutcome) -> None:
        """Extrait et range le compte rendu d'une réunion ; une erreur ne stoppe pas."""
        source = meeting_source(session, meeting.id)
        messages = build_minutes_messages(meeting.title, meeting.date, source)
        outcome.model = self._llm.model
        try:
            result = self._llm.complete(messages, schema=MinutesOut)
        except LLMError:
            session.rollback()  # rien n'est écrit pour cette réunion (specs/06 §4.3, étape 3)
            outcome.errors += 1
            return
        _apply_limits(result.parsed)
        _create_minutes(session, meeting.id, 1, result.parsed, source)
        outcome.processed += 1
        outcome.prompt_tokens += result.prompt_tokens or 0
        outcome.completion_tokens += result.completion_tokens or 0


def meeting_source(session: Session, meeting_id: int) -> str:
    """Le texte source d'une réunion (specs/06 §4.2).

    Avec un seul transcript, c'est son texte ; avec plusieurs, chaque texte
    est précédé d'un intertitre `## Source {n} : {libellé}`, par `id`
    croissant, les blocs séparés par une ligne vide.
    """
    transcripts = session.scalars(
        select(Transcript).where(Transcript.meeting_id == meeting_id).order_by(Transcript.id)
    ).all()
    if len(transcripts) == 1:
        return transcripts[0].text
    blocks = [
        f"## Source {index} : {_SOURCE_LABELS[transcript.source]}\n{transcript.text}"
        for index, transcript in enumerate(transcripts, start=1)
    ]
    return "\n\n".join(blocks)


def validate_minutes(
    session: Session, minutes_id: int, delete_audio: bool = True
) -> Minutes:
    """Valide un compte rendu `brouillon` (specs/06 §8.2).

    Lève `ValidationBlocked` si le compte rendu est déjà validé ou si un
    extrait reste à vérifier, sans rien modifier. Sinon : nouveau rendu dans
    `content_md`, état `valide`, export `brouillons/AAAA-MM-JJ_cr_<id>.md`,
    brouillon de message `envoi_cr` aux participants et, si `delete_audio`,
    purge des audios traités de la réunion. L'appelant valide la session.
    """
    minutes = session.get(Minutes, minutes_id)
    if minutes is None:
        raise ValueError("Compte rendu inconnu.")
    _ensure_validatable(session, minutes)
    meeting = session.get(Meeting, minutes.meeting_id)
    decisions = _minutes_decisions(session, minutes.id)
    actions = _minutes_actions(session, minutes.id)
    minutes.content_md = render_minutes(
        meeting, minutes, decisions, actions, list(minutes.open_points), minutes.next_meeting
    )
    minutes.status = DocStatus.VALIDE
    _write_export(meeting, minutes)
    _create_envoi_cr(session, meeting, minutes)
    if delete_audio:
        purge_audio(session, meeting.id)
    return minutes


def _ensure_validatable(session: Session, minutes: Minutes) -> None:
    """Lève `ValidationBlocked` si validé ou si un extrait reste à vérifier."""
    if minutes.status == DocStatus.VALIDE:
        raise ValidationBlocked("Ce compte rendu est déjà validé.")
    pending = _unverified_count(session, minutes)
    if pending:
        raise ValidationBlocked(
            f"{pending} élément(s) restent à vérifier. "
            "Confirme-les ou supprime-les avant de valider."
        )


def _create_envoi_cr(session: Session, meeting: Meeting, minutes: Minutes) -> None:
    """Brouillon `envoi_cr` aux participants (specs/06 §8.2, étape 6)."""
    create_draft(
        session,
        kind=DraftKind.ENVOI_CR,
        recipients=list(meeting.event.attendees) if meeting.event is not None else [],
        subject=f"Compte rendu : {meeting.title}, {meeting.date.strftime('%d.%m.%Y')}",
        body=minutes.content_md,
        meeting_id=meeting.id,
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


def _minutes_decisions(session: Session, minutes_id: int) -> list[Decision]:
    """Les décisions d'un compte rendu, par `id` croissant."""
    return list(
        session.scalars(
            select(Decision).where(Decision.minutes_id == minutes_id).order_by(Decision.id)
        ).all()
    )


def _minutes_actions(session: Session, minutes_id: int) -> list[ActionItem]:
    """Les actions d'un compte rendu, par `id` croissant."""
    return list(
        session.scalars(
            select(ActionItem)
            .where(ActionItem.minutes_id == minutes_id)
            .order_by(ActionItem.id)
        ).all()
    )


def _write_export(meeting: Meeting, minutes: Minutes) -> None:
    """L'export `brouillons/AAAA-MM-JJ_cr_<id>.md` (specs/06 §8.2, étape 5)."""
    folder = paths().drafts
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{meeting.date:%Y-%m-%d}_cr_{minutes.id}.md"
    (folder / name).write_text(minutes.content_md, encoding="utf-8")


def _eligible_meetings(session: Session) -> list[Meeting]:
    """Réunions avec au moins un transcript et aucun compte rendu (specs/06 §4.3)."""
    return list(
        session.scalars(
            select(Meeting)
            .where(
                Meeting.id.in_(select(Transcript.meeting_id)),
                ~Meeting.id.in_(select(Minutes.meeting_id)),
            )
            .order_by(Meeting.date, Meeting.id)
        ).all()
    )


def _current_minutes(session: Session, meeting_id: int) -> Minutes | None:
    """Le compte rendu de plus grande version d'une réunion (specs/06 §4.4)."""
    return session.scalars(
        select(Minutes)
        .where(Minutes.meeting_id == meeting_id)
        .order_by(Minutes.version.desc())
    ).first()


def _apply_limits(response: MinutesOut) -> None:
    """Résumé coupé à 120 mots, extraits coupés à 200 caractères (specs/06 §4.3)."""
    response.summary = " ".join(response.summary.split()[:_SUMMARY_MAX_WORDS])
    for item in response.decisions:
        item.quote = _trim_quote(item.quote)
    for item in response.actions:
        item.quote = _trim_quote(item.quote)


def _trim_quote(quote: str) -> str:
    """Un extrait coupé reste une sous-chaîne de la source (specs/06 §4.3, étape 4)."""
    return quote[:_QUOTE_MAX_CHARS]


def _create_minutes(
    session: Session, meeting_id: int, version: int, response: MinutesOut, source: str
) -> Minutes:
    """Le compte rendu et ses éléments, dans une seule transaction (specs/06 §4.3).

    Chaque extrait est contrôlé contre la source et `verified` porte le
    résultat (specs/06 §5) ; `content_md` reçoit le rendu Markdown une fois
    les éléments créés (specs/06 §4.3, §7).
    """
    minutes = Minutes(
        meeting_id=meeting_id,
        version=version,
        content_md="",  # rempli plus bas, une fois les éléments créés (specs/06 §7)
        summary=response.summary,
        open_points=list(response.open_points),
        next_meeting=response.next_meeting,
        status=DocStatus.BROUILLON,
        created_at=clock.now(),
    )
    session.add(minutes)
    session.flush()  # l'identifiant du compte rendu est nécessaire aux éléments
    decisions = [
        _add_decision(session, meeting_id, minutes.id, item, source)
        for item in response.decisions
    ]
    actions = [
        _add_action_item(session, meeting_id, minutes.id, item, source)
        for item in response.actions
    ]
    meeting = session.get(Meeting, meeting_id)
    minutes.content_md = render_minutes(
        meeting,
        minutes,
        decisions,
        actions,
        list(response.open_points),
        response.next_meeting,
    )
    session.commit()
    return minutes


def _add_decision(
    session: Session, meeting_id: int, minutes_id: int, item: DecisionOut, source: str
) -> Decision:
    """Une décision et le contrôle de son extrait (specs/06 §5)."""
    decision = Decision(
        meeting_id=meeting_id,
        minutes_id=minutes_id,
        text=item.text,
        quote=item.quote,
        verified=_is_verified(item.quote, source),
    )
    session.add(decision)
    return decision


def _add_action_item(
    session: Session, meeting_id: int, minutes_id: int, item: ActionOut, source: str
) -> ActionItem:
    """Une action et le contrôle de son extrait (specs/06 §5)."""
    action = ActionItem(
        meeting_id=meeting_id,
        minutes_id=minutes_id,
        description=item.description,
        owner=item.owner,
        due_date=item.due_date,
        quote=item.quote,
        verified=_is_verified(item.quote, source),
    )
    session.add(action)
    return action


def _is_verified(quote: str, source: str) -> bool:
    """Le contrôle déterministe de l'extrait contre la source (specs/06 §5)."""
    return verify_quote(quote, source).found


def _delete_unvalidated_items(session: Session, meeting_id: int) -> None:
    """Décisions et actions des comptes rendus non validés (specs/06 §4.4, étape 3)."""
    unvalidated = select(Minutes.id).where(
        Minutes.meeting_id == meeting_id, Minutes.status != DocStatus.VALIDE
    )
    session.execute(
        delete(Decision).where(
            Decision.meeting_id == meeting_id, Decision.minutes_id.in_(unvalidated)
        )
    )
    session.execute(
        delete(ActionItem).where(
            ActionItem.meeting_id == meeting_id, ActionItem.minutes_id.in_(unvalidated)
        )
    )
