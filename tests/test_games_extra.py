import json
from unittest.mock import MagicMock

from bot import games
from bot.db import Database
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "games.db"))
    db.init()
    return db


def test_hangman_wordle_mastermind_win(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        db.set_game(
            "U1",
            "hangman",
            json.dumps({"board": [], "data": {"word": "abc", "guessed": [], "wrong": 0}, "done": False}),
        )
        assert "`a _ _`" in games.move("U1", "a")
        assert "`a b _`" in games.move("U1", "b")
        assert "you got it" in games.move("U1", "c")

        db.set_game(
            "U1",
            "wordle",
            json.dumps({"board": [], "data": {"answer": "crane", "guesses": []}, "done": False}),
        )
        assert "got it" in games.move("U1", "crane")

        db.set_game(
            "U1",
            "mastermind",
            json.dumps({"board": [], "data": {"secret": ["R", "G", "B", "Y"], "guesses": []}, "done": False}),
        )
        assert "cracked it" in games.move("U1", "R G B Y")
    finally:
        runtime.db = old
