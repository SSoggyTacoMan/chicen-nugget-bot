import json

from bot import games
from bot.db import Database
from bot.runtime import runtime


def _db(tmp_path):
    db = Database(str(tmp_path / "games.db"))
    db.init()
    return db


def _set_board(db, user, game, board, done=False):
    db.set_game(
        user,
        game,
        json.dumps({"board": board, "data": {}, "done": done}),
    )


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


def test_connect4_draw_ends_game_instead_of_crashing(tmp_path):
    # One empty cell (top of column 1); dropping there fills the board with
    # no four-in-a-row. Previously the AI was then asked to move on a full
    # board, which raised IndexError and left the game unfinished.
    board = [' ', 'O', 'O', 'X', 'O', 'O', 'X', 'O', 'O', 'X', 'O', 'X', 'X', 'O', 'O',
             'O', 'X', 'X', 'X', 'O', 'O', 'X', 'X', 'O', 'O', 'O', 'X', 'O', 'X',
             'X', 'O', 'X', 'O', 'X', 'X', 'O', 'X', 'X', 'O', 'X', 'O', 'X']
    assert len(board) == 42 and not games._c4_full(board)
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        _set_board(db, "U1", "connect4", board)
        out = games.move("U1", "1")
        assert "draw." in out, out
        assert "you dropped in column 1" in out
        # The game must be marked done, so further moves are refused.
        assert "that game is over" in games.move("U1", "2")
    finally:
        runtime.db = old


def test_unknown_game_name_is_rejected_with_options(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        out = games.new_game("U1", "battleship")
        assert "unknown game" in out
        for name in games.GAMES:
            assert name in out
        # The default still works.
        assert "your move" in games.new_game("U1")
    finally:
        runtime.db = old


def test_corrupt_board_is_reported_not_crashing(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        _set_board(db, "U1", "tictactoe", ["X"])
        assert "broken" in games.move("U1", "5")
        _set_board(db, "U1", "connect4", [" "] * 10)
        assert "broken" in games.move("U1", "3")
    finally:
        runtime.db = old


def test_unknown_saved_game_is_reported_not_crashing(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        db.set_game(
            "U1", "checkers",
            json.dumps({"board": [], "data": {}, "done": False}),
        )
        assert "broken" in games.status("U1")
        assert "broken" in games.move("U1", "e4")
    finally:
        runtime.db = old


def test_no_game_hint_points_at_the_real_command(tmp_path):
    db = _db(tmp_path)
    old = runtime.db
    runtime.db = db
    try:
        assert "/nugget game new" in games.status("U1")
        assert "wordle" in games.status("U1")
        assert "/nugget game new" in games.move("U1", "5")
    finally:
        runtime.db = old


def test_unknown_game_name_is_injection_safe(tmp_path):
    from types import SimpleNamespace

    from bot import games

    old = (runtime.db, runtime.settings)
    runtime.db = Database(str(tmp_path / "g.db"))
    runtime.db.init()
    runtime.settings = SimpleNamespace(owner_user_id="U1")
    try:
        out = games.new_game("U1", "x` <@U999> <!channel>")
        assert "<@U999>" not in out and "<!channel>" not in out
        # new_game lowercases the name before echoing it
        assert "&lt;@u999&gt;" in out and "&lt;!channel&gt;" in out
    finally:
        runtime.db, runtime.settings = old
