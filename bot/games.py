"""Small DM games with the rules kept in code.

Tic-tac-toe and Connect 4, one game per person, persisted in SQLite. The model
only talks; the engine owns the board and the bot's move.
"""

from __future__ import annotations

import json
import logging
import random
from typing import Any

from bot.runtime import runtime

logger = logging.getLogger(__name__)

GAMES = ("tictactoe", "connect4")
TTT_LINES = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
)


def _db():
    return runtime.db


def _save(user_id: str, game: str, board: list[str], done: bool = False) -> None:
    db = _db()
    if db is not None:
        db.set_game(user_id, game, json.dumps({"board": board, "done": done}))


def _load(user_id: str) -> dict[str, Any] | None:
    db = _db()
    row = db.game(user_id) if db is not None else None
    if not row:
        return None
    try:
        state = json.loads(row.get("state") or "{}")
    except (TypeError, ValueError):
        return None
    state["game"] = row.get("game")
    return state


def _ttt_render(board: list[str]) -> str:
    rows = []
    for r in range(3):
        rows.append(" ".join(board[r * 3 + c] if board[r * 3 + c] != " " else "·" for c in range(3)))
    return "```\n" + "\n".join(rows) + "\n```"


def _ttt_winner(board: list[str]) -> str | None:
    for a, b, c in TTT_LINES:
        if board[a] != " " and board[a] == board[b] == board[c]:
            return board[a]
    return None


def _ttt_full(board: list[str]) -> bool:
    return all(cell != " " for cell in board)


def _ttt_ai(board: list[str]) -> int:
    empty = [i for i, cell in enumerate(board) if cell == " "]
    for player in ("O", "X"):
        for index in empty:
            board[index] = player
            won = _ttt_winner(board) == player
            board[index] = " "
            if won:
                return index
    for preferred in (4, 0, 2, 6, 8, 1, 3, 5, 7):
        if preferred in empty:
            return preferred
    return random.choice(empty)


def _c4_winner(board: list[str]) -> str | None:
    rows, cols = 6, 7
    for r in range(rows):
        for c in range(cols):
            cell = board[r * cols + c]
            if cell == " ":
                continue
            for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                cells = []
                for step in range(4):
                    rr, cc = r + dr * step, c + dc * step
                    if not (0 <= rr < rows and 0 <= cc < cols):
                        break
                    cells.append(board[rr * cols + cc])
                if len(cells) == 4 and all(item == cell for item in cells):
                    return cell
    return None


def _c4_drop(board: list[str], col: int, player: str) -> int | None:
    for row in range(5, -1, -1):
        index = row * 7 + col
        if board[index] == " ":
            board[index] = player
            return row
    return None


def _c4_valid(board: list[str], col: int) -> bool:
    return board[col] == " "


def _c4_ai(board: list[str]) -> int:
    valid = [col for col in range(7) if _c4_valid(board, col)]
    for player in ("O", "X"):
        for col in valid:
            index = next(
                (row * 7 + col for row in range(5, -1, -1) if board[row * 7 + col] == " "),
                None,
            )
            if index is None:
                continue
            board[index] = player
            won = _c4_winner(board) == player
            board[index] = " "
            if won:
                return col
    for preferred in (3, 2, 4, 1, 5, 0, 6):
        if preferred in valid:
            return preferred
    return random.choice(valid)


def _c4_render(board: list[str]) -> str:
    rows = []
    for r in range(6):
        rows.append(" ".join(board[r * 7 + c] if board[r * 7 + c] != " " else "·" for c in range(7)))
    rows.append("1 2 3 4 5 6 7")
    return "```\n" + "\n".join(rows) + "\n```"


def _result(board: list[str], winner: str | None) -> str:
    if winner == "X":
        return "you win."
    if winner == "O":
        return "i win."
    return "draw." if all(cell != " " for cell in board) else "ongoing."


def new_game(user_id: str, game: str = "tictactoe") -> str:
    game = game if game in GAMES else "tictactoe"
    board = [" "] * (9 if game == "tictactoe" else 42)
    _save(user_id, game, board)
    render = _ttt_render if game == "tictactoe" else _c4_render
    return f"new {game}. you're X, i'm O. your move.\n{render(board)}"


def status(user_id: str) -> str:
    state = _load(user_id)
    if not state:
        return "no game running. start one with `play_game`."
    board = state.get("board") or []
    game = state.get("game") or "tictactoe"
    render = _ttt_render if game == "tictactoe" else _c4_render
    winner = _ttt_winner(board) if game == "tictactoe" else _c4_winner(board)
    return f"{game}: {_result(board, winner)}\n{render(board)}"


def move(user_id: str, raw_move: int) -> str:
    state = _load(user_id)
    if not state:
        return "no game running. start one with `play_game`."
    if state.get("done"):
        return "that game is over. start a new one."
    game = state.get("game") or "tictactoe"
    board = list(state.get("board") or [])
    if game == "tictactoe":
        if not 1 <= raw_move <= 9 or board[raw_move - 1] != " ":
            return "pick an empty square, 1-9."
        board[raw_move - 1] = "X"
        winner = _ttt_winner(board)
        if winner or _ttt_full(board):
            _save(user_id, game, board, done=True)
            return f"you placed X at {raw_move}. {_result(board, winner)}\n{_ttt_render(board)}"
        ai = _ttt_ai(board)
        board[ai] = "O"
        winner = _ttt_winner(board)
        done = bool(winner or _ttt_full(board))
        _save(user_id, game, board, done=done)
        return (
            f"you placed X at {raw_move}; i placed O at {ai + 1}. "
            f"{_result(board, winner)}\n{_ttt_render(board)}"
        )
    col = raw_move - 1
    if not 0 <= col < 7 or not _c4_valid(board, col):
        return "pick a column, 1-7, that is not full."
    _c4_drop(board, col, "X")
    winner = _c4_winner(board)
    if winner:
        _save(user_id, game, board, done=True)
        return f"you dropped in column {raw_move}. {_result(board, winner)}\n{_c4_render(board)}"
    ai = _c4_ai(board)
    _c4_drop(board, ai, "O")
    winner = _c4_winner(board)
    done = bool(winner)
    _save(user_id, game, board, done=done)
    return (
        f"you dropped in column {raw_move}; i dropped in column {ai + 1}. "
        f"{_result(board, winner)}\n{_c4_render(board)}"
    )


def quit_game(user_id: str) -> str:
    return "game cleared." if _db() and _db().clear_game(user_id) else "no game to clear."


__all__ = ["GAMES", "move", "new_game", "quit_game", "status"]
