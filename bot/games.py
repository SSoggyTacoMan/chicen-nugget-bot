"""Small DM games with the rules kept in code.

Tic-tac-toe and Connect 4 have an engine opponent; Hangman, Wordle and
Mastermind are single-player puzzles with a secret the engine owns. One game
per person, persisted in SQLite. The model only talks; the engine owns state.
"""

from __future__ import annotations

import json
import logging
import random
from typing import Any

from bot.runtime import runtime
from bot.utils.text import inline_code

logger = logging.getLogger(__name__)

GAMES = ("tictactoe", "connect4", "hangman", "wordle", "mastermind")
TTT_LINES = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
)
HANGMAN_WORDS = (
    "nugget", "slack", "python", "waffle", "rocket", "penguin",
    "keyboard", "pancake", "lantern", "compiler", "sprinkles",
)
WORDLE_WORDS = (
    "crane", "slate", "adieu", "story", "pilot", "mango", "beach",
    "flint", "ghost", "jolly", "knack", "lucky", "mercy", "nifty",
    "ocean", "pixel", "queen", "roast", "sugar", "tiger", "vivid",
    "waltz", "yield", "zebra",
)
MASTERMIND_COLORS = ("R", "G", "B", "Y", "O", "P")
_COLOR_EMOJI = {"R": "🟥", "G": "🟩", "B": "🟦", "Y": "🟨", "O": "🟧", "P": "🟪"}


def _db():
    return runtime.db


def _save(
    user_id: str,
    game: str,
    *,
    board: list[str] | None = None,
    data: dict[str, Any] | None = None,
    done: bool = False,
) -> None:
    db = _db()
    if db is not None:
        db.set_game(
            user_id,
            game,
            json.dumps({"board": board or [], "data": data or {}, "done": done}),
        )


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


# ---------------------------------------------------------------- tic-tac-toe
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
    return random.choice(empty) if empty else -1


# ------------------------------------------------------------------ connect4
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


def _c4_full(board: list[str]) -> bool:
    return all(cell != " " for cell in board)


def _c4_ai(board: list[str]) -> int:
    valid = [col for col in range(7) if _c4_valid(board, col)]
    if not valid:
        return -1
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


def _duel_result(board: list[str], winner: str | None) -> str:
    if winner == "X":
        return "you win."
    if winner == "O":
        return "i win."
    return "draw." if all(cell != " " for cell in board) else "ongoing."


# -------------------------------------------------------------------- hangman
def _hangman_render(data: dict[str, Any]) -> str:
    word = str(data.get("word") or "")
    guessed = set(data.get("guessed") or [])
    shown = " ".join(letter if letter in guessed else "_" for letter in word)
    wrong = int(data.get("wrong") or 0)
    misses = ", ".join(sorted(letter for letter in guessed if letter not in word)) or "none"
    return (
        f"`{shown}`\n"
        f"wrong guesses: {wrong}/6 · letters tried: {misses}"
    )


def _hangman_new() -> tuple[dict[str, Any], str]:
    data = {"word": random.choice(HANGMAN_WORDS), "guessed": [], "wrong": 0}
    return data, "new hangman. guess one letter at a time.\n" + _hangman_render(data)


def _hangman_move(data: dict[str, Any], raw: str) -> tuple[dict[str, Any], str, bool]:
    letter = (raw or "").strip().lower()
    if len(letter) != 1 or not letter.isalpha():
        return data, "guess one letter at a time.", False
    guessed = list(data.get("guessed") or [])
    if letter in guessed:
        return data, f"you already tried `{letter}`.", False
    guessed.append(letter)
    word = str(data.get("word") or "")
    if letter not in word:
        data["wrong"] = int(data.get("wrong") or 0) + 1
    data["guessed"] = guessed
    if all(item in guessed for item in set(word)):
        return data, f"you got it: **{word}**.\n" + _hangman_render(data), True
    if int(data.get("wrong") or 0) >= 6:
        return data, f"out of guesses. the word was **{word}**.\n" + _hangman_render(data), True
    return data, _hangman_render(data), False


# --------------------------------------------------------------------- wordle
def _wordle_score(guess: str, answer: str) -> list[str]:
    result = ["⬛"] * 5
    answer_chars = list(answer)
    used = [False] * 5
    for i, letter in enumerate(guess):
        if letter == answer_chars[i]:
            result[i] = "🟩"
            used[i] = True
    for i, letter in enumerate(guess):
        if result[i] == "🟩":
            continue
        for j, candidate in enumerate(answer_chars):
            if not used[j] and candidate == letter:
                result[i] = "🟨"
                used[j] = True
                break
    return result


def _wordle_render(data: dict[str, Any]) -> str:
    lines = [f"`{guess}`  {''.join(score)}" for guess, score in data.get("guesses") or []]
    left = 6 - len(lines)
    return "\n".join(lines + ([f"{left} guesses left"] if left > 0 else []))


def _wordle_new() -> tuple[dict[str, Any], str]:
    data = {"answer": random.choice(WORDLE_WORDS), "guesses": []}
    return data, "new wordle. guess a five-letter word.\n" + _wordle_render(data)


def _wordle_move(data: dict[str, Any], raw: str) -> tuple[dict[str, Any], str, bool]:
    guess = (raw or "").strip().lower()
    if len(guess) != 5 or not guess.isalpha():
        return data, "guess a five-letter word.", False
    guesses = list(data.get("guesses") or [])
    answer = str(data.get("answer") or "")
    guesses.append([guess, _wordle_score(guess, answer)])
    data["guesses"] = guesses
    if guess == answer:
        return data, f"got it in {len(guesses)}: **{answer}**.\n" + _wordle_render(data), True
    if len(guesses) >= 6:
        return data, f"out of guesses. the word was **{answer}**.\n" + _wordle_render(data), True
    return data, _wordle_render(data), False


# ----------------------------------------------------------------- mastermind
def _mastermind_score(secret: list[str], guess: list[str]) -> tuple[int, int]:
    exact = sum(1 for a, b in zip(secret, guess) if a == b)
    secret_left = [a for a, b in zip(secret, guess) if a != b]
    guess_left = [b for a, b in zip(secret, guess) if a != b]
    partial = 0
    for color in set(guess_left):
        partial += min(secret_left.count(color), guess_left.count(color))
    return exact, partial


def _mastermind_render(data: dict[str, Any]) -> str:
    lines = []
    for guess, exact, partial in data.get("guesses") or []:
        colors = " ".join(_COLOR_EMOJI.get(item, item) for item in guess)
        lines.append(f"{colors}  {'●' * exact}{'○' * partial}")
    left = 10 - len(lines)
    return "\n".join(lines + ([f"{left} guesses left · colors: R G B Y O P"] if left > 0 else []))


def _mastermind_new() -> tuple[dict[str, Any], str]:
    data = {"secret": [random.choice(MASTERMIND_COLORS) for _ in range(4)], "guesses": []}
    return data, "new mastermind. guess four colors: R G B Y O P.\n" + _mastermind_render(data)


def _mastermind_move(data: dict[str, Any], raw: str) -> tuple[dict[str, Any], str, bool]:
    guess = [item.upper() for item in (raw or "").replace(",", " ").split() if item]
    if len(guess) != 4 or any(item not in MASTERMIND_COLORS for item in guess):
        return data, "guess four colors from R G B Y O P.", False
    secret = list(data.get("secret") or [])
    exact, partial = _mastermind_score(secret, guess)
    guesses = list(data.get("guesses") or [])
    guesses.append([guess, exact, partial])
    data["guesses"] = guesses
    if exact == 4:
        return data, f"cracked it in {len(guesses)}: {' '.join(guess)}.\n" + _mastermind_render(data), True
    if len(guesses) >= 10:
        return data, f"out of guesses. the code was {' '.join(secret)}.\n" + _mastermind_render(data), True
    return data, _mastermind_render(data), False


# -------------------------------------------------------------------- public
def _render(state: dict[str, Any]) -> str:
    game = state.get("game")
    if game == "tictactoe":
        return _ttt_render(list(state.get("board") or []))
    if game == "connect4":
        return _c4_render(list(state.get("board") or []))
    if game == "hangman":
        return _hangman_render(state.get("data") or {})
    if game == "wordle":
        return _wordle_render(state.get("data") or {})
    return _mastermind_render(state.get("data") or {})


def new_game(user_id: str, game: str | None = None) -> str:
    game = (game or "tictactoe").strip().lower()
    if game not in GAMES:
        return f"unknown game `{inline_code(str(game))}`. pick one of: {', '.join(GAMES)}."
    if game in {"tictactoe", "connect4"}:
        board = [" "] * (9 if game == "tictactoe" else 42)
        _save(user_id, game, board=board)
        render = _ttt_render if game == "tictactoe" else _c4_render
        return f"new {game}. you're X, i'm O. your move.\n{render(board)}"
    if game == "hangman":
        data, text = _hangman_new()
    elif game == "wordle":
        data, text = _wordle_new()
    else:
        data, text = _mastermind_new()
    _save(user_id, game, data=data)
    return text


def status(user_id: str) -> str:
    state = _load(user_id)
    if not state:
        return "no game running. start one: `/nugget game new <tictactoe|connect4|hangman|wordle|mastermind>`."
    game = state.get("game") or "tictactoe"
    if game not in GAMES:
        return "saved game is broken. start a new one."
    if game == "tictactoe":
        board = list(state.get("board") or [])
        return f"tictactoe: {_duel_result(board, _ttt_winner(board))}\n{_ttt_render(board)}"
    if game == "connect4":
        board = list(state.get("board") or [])
        return f"connect4: {_duel_result(board, _c4_winner(board))}\n{_c4_render(board)}"
    return f"{game}:\n{_render(state)}"


def move(user_id: str, raw_move: str) -> str:
    state = _load(user_id)
    if not state:
        return "no game running. start one: `/nugget game new <tictactoe|connect4|hangman|wordle|mastermind>`."
    if state.get("done"):
        return "that game is over. start a new one."
    game = state.get("game") or "tictactoe"
    if game not in GAMES:
        return "saved game is broken. start a new one."
    raw = str(raw_move or "").strip()
    if game == "tictactoe":
        try:
            number = int(raw)
        except ValueError:
            return "pick a square, 1-9."
        board = list(state.get("board") or [])
        if len(board) != 9:
            return "saved game is broken. start a new one."
        if not 1 <= number <= 9 or board[number - 1] != " ":
            return "pick an empty square, 1-9."
        board[number - 1] = "X"
        winner = _ttt_winner(board)
        if winner or _ttt_full(board):
            _save(user_id, game, board=board, done=True)
            return f"you placed X at {number}. {_duel_result(board, winner)}\n{_ttt_render(board)}"
        ai = _ttt_ai(board)
        if ai >= 0:
            board[ai] = "O"
        winner = _ttt_winner(board)
        done = bool(winner or _ttt_full(board))
        _save(user_id, game, board=board, done=done)
        return (
            f"you placed X at {number}; i placed O at {ai + 1}. "
            f"{_duel_result(board, winner)}\n{_ttt_render(board)}"
        )
    if game == "connect4":
        try:
            column = int(raw)
        except ValueError:
            return "pick a column, 1-7."
        board = list(state.get("board") or [])
        if len(board) != 42:
            return "saved game is broken. start a new one."
        col = column - 1
        if not 0 <= col < 7 or not _c4_valid(board, col):
            return "pick a column, 1-7, that is not full."
        _c4_drop(board, col, "X")
        winner = _c4_winner(board)
        if winner or _c4_full(board):
            # A full board with no winner is a draw; without this the AI move
            # below would be asked to play on a full board.
            _save(user_id, game, board=board, done=True)
            return f"you dropped in column {column}. {_duel_result(board, winner)}\n{_c4_render(board)}"
        ai = _c4_ai(board)
        if ai >= 0:
            _c4_drop(board, ai, "O")
        winner = _c4_winner(board)
        done = bool(winner) or _c4_full(board)
        _save(user_id, game, board=board, done=done)
        return (
            f"you dropped in column {column}; i dropped in column {ai + 1}. "
            f"{_duel_result(board, winner)}\n{_c4_render(board)}"
        )
    data = dict(state.get("data") or {})
    if game == "hangman":
        data, text, done = _hangman_move(data, raw)
    elif game == "wordle":
        data, text, done = _wordle_move(data, raw)
    else:
        data, text, done = _mastermind_move(data, raw)
    _save(user_id, game, data=data, done=done)
    return text


def quit_game(user_id: str) -> str:
    return "game cleared." if _db() and _db().clear_game(user_id) else "no game to clear."


__all__ = ["GAMES", "move", "new_game", "quit_game", "status"]
