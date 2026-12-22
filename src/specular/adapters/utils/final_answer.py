"""The agent's final answer, kept apart from its activity log.

An adapter writes two files for a turn. ``--log`` is for people: it lists the
agent's tool calls and the notes between them. The file beside it named by
``last_message_path`` holds only the final answer, and is the only one Specular
reads an answer from. Every adapter must save it when a turn succeeds.
"""

from __future__ import annotations

from pathlib import Path


def last_message_path(log_path: Path) -> Path:
    """Where the final answer of the turn logged at ``log_path`` is saved.

    The Bash adapters spell this ``${LOG_FILE%.log}.last-message.txt``.
    """
    return Path(str(log_path).removesuffix(".log") + ".last-message.txt")


def read_answer(log_path: Path) -> str:
    """The turn's final answer, or ``""`` when the adapter saved none."""
    path = last_message_path(log_path)
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def save_answer(log_path: Path, text: str) -> None:
    """Replace the saved answer; an empty one only removes the previous turn's.

    The old path is removed first so that a link the agent left there is never
    written through.
    """
    path = last_message_path(log_path)
    path.unlink(missing_ok=True)
    if text.strip():
        path.write_text(text.strip() + "\n", encoding="utf-8", errors="replace")
