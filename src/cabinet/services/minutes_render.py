"""Rendu Markdown du compte rendu d'une réunion (specs/06 §7).

Le texte est recalculé après l'extraction, après chaque correction de
l'utilisateur et juste avant la validation (specs/06 §4.3, §8). Chaque
décision ou action dont l'extrait n'est pas vérifié porte la mention
« (à vérifier) » ; les cellules du tableau échappent le `|` et remplacent
le saut de ligne par une espace.
"""

from __future__ import annotations

from cabinet.db.models import ActionItem, Decision, Meeting, Minutes


def render_minutes(
    meeting: Meeting,
    minutes: Minutes,
    decisions: list[Decision],
    actions: list[ActionItem],
    open_points: list[str],
    next_meeting: str | None,
) -> str:
    """Le compte rendu complet au gabarit exact de `specs/06 §7`."""
    lines: list[str] = [f"# Compte rendu : {meeting.title}", ""]
    lines.append(f"Date : {meeting.date.strftime('%d.%m.%Y')}")
    lines.append("")
    sections = [
        ("Participants", _participants(meeting)),
        ("Résumé", [minutes.summary]),
        ("Décisions", _decisions(decisions)),
        ("Actions", _actions(actions)),
        ("Points ouverts", _bullets(open_points, "Aucun point ouvert.")),
        ("Prochaine séance", [next_meeting] if next_meeting else ["Non précisée."]),
    ]
    for title, content in sections:
        lines.extend([f"## {title}", "", *content, ""])
    return "\n".join(lines)


def _participants(meeting: Meeting) -> list[str]:
    """Les adresses des participants, ou « Non renseignés. » (specs/06 §7)."""
    attendees = meeting.event.attendees if meeting.event is not None else []
    return [f"- {address}" for address in attendees] or ["Non renseignés."]


def _decisions(decisions: list[Decision]) -> list[str]:
    """Les décisions en liste, « (à vérifier) » si l'extrait n'est pas vérifié."""
    if not decisions:
        return ["Aucune décision relevée."]
    lines = []
    for decision in decisions:
        line = f"- {decision.text}"
        if not decision.verified:
            line += " (à vérifier)"
        lines.append(line)
    return lines


def _actions(actions: list[ActionItem]) -> list[str]:
    """Le tableau des actions, ou « Aucune action relevée. » sans tableau."""
    if not actions:
        return ["Aucune action relevée."]
    lines = ["| Action | Responsable | Échéance |", "| --- | --- | --- |"]
    for action in actions:
        lines.append(_action_row(action))
    return lines


def _action_row(action: ActionItem) -> str:
    """Une ligne du tableau, cellules échappées (specs/06 §7)."""
    description = _cell(action.description)
    if not action.verified:
        description += " (à vérifier)"
    owner = _cell(action.owner) if action.owner else "non précisé"
    due = action.due_date.strftime("%d.%m.%Y") if action.due_date else "non précisée"
    return f"| {description} | {owner} | {due} |"


def _cell(text: str) -> str:
    """Une cellule de tableau : `|` échappé, saut de ligne remplacé par une espace."""
    return text.replace("|", "\\|").replace("\n", " ")


def _bullets(items: list[str], empty_text: str) -> list[str]:
    """Des puces `- {élément}`, ou le texte de repli si la liste est vide."""
    return [f"- {item}" for item in items] or [empty_text]
