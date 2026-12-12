"""Nugget facts: tiny bits of branded delight."""

from __future__ import annotations

import random

from bot.slack_api import post
from bot.utils.text import escape_mrkdwn

FACTS = (
    "the chicken nugget was popularised in the 1950s by Robert C. Baker, a Cornell food scientist.",
    "nuggets are usually made from ground meat, not a single cut: shaping is part of the magic.",
    "the word 'nugget' originally meant a small lump of native metal, usually gold.",
    "a nugget's crispy shell is a Maillard reaction: sugars and proteins browning together.",
    "the average chicken nugget is roughly 15–20% breading, depending on who you ask.",
    "nuggets freeze well, which is a big reason they became a supermarket staple.",
    "the first frozen chicken nuggets hit US grocery shelves in the early 1960s.",
    "nugget shapes vary by market: stars, dinosaurs, letters, and the classic boot-ish blob.",
    "the nugget-to-sauce ratio is a serious field of personal research.",
    "a 4-piece nugget order is a snack; a 20-piece is a personality.",
    "nuggets are a delivery vehicle for sauce, and that is valid.",
    "the plural 'nuggets' is also slang for small useful pieces of knowledge. like this one.",
    "nuggets are best friends with waffle fries and honey mustard.",
    "a cold nugget is a tragedy; a reheated nugget is a comeback story.",
    "the crispiness scale runs from 'sad soggy' to 'structurally impressive'.",
    "nuggets have a long history in school cafeterias and childhood nostalgia.",
    "the ideal nugget has a crunchy edge, a soft middle, and no dry patches.",
    "nuggets are technically a formed food product, which makes them engineering.",
    "there is no wrong dipping sauce, only stronger and weaker opinions.",
    "a nugget in a burger is just a chicken sandwich with extra confidence.",
    "the nugget emoji doesn't exist yet, which is a global oversight.",
    "this bot is named after a nugget and takes that responsibility seriously.",
    "nuggets pair well with pickles, hot honey, ranch, and chaos.",
    "if you drop a nugget, the five-second rule applies only to the brave.",
    "the best nugget is the one someone else ordered and you get to steal.",
    "the world's largest chicken nugget weighed over 700 pounds, which is less impressive than it sounds.",
    "nuggets are served in more than 100 countries, usually with a local dipping sauce.",
    "the Maillard reaction that browns a nugget starts around 140°C, well before deep-frying temperatures.",
    "a nugget's breading is often seasoned separately from the meat, so the crust carries the flavor.",
    "some nuggets are made with whole muscle meat instead of ground meat, and you can usually tell by the texture.",
    "the chicken nugget predates the Chicken McNugget by decades; Baker published his recipe in 1963.",
    "nuggets travel well because the crust seals the inside; that is also why they reheat unevenly.",
    "air-frying a nugget gets most of the crunch with a fraction of the oil.",
    "the sauce-to-nugget ratio is measured in dips per bite, and experts agree more is better.",
    "a nugget dropped in sauce is no longer a nugget; it is a dumpling with ambition.",
    "the record for most nuggets eaten in one sitting belongs to competitive eating, where nobody wins.",
    "nuggets were reportedly a favorite of several US presidents, which says something about the office.",
    "the word 'nugget' shows up in mining, computing, and cooking; only one of them is edible.",
    "a nugget reheated in an air fryer at 200°C for four minutes is the closest thing to resurrection we have.",
    "the space between the breading and the meat is where the steam goes, and that is why the crust stays crisp.",
    "nuggets are proof that ground meat, seasoning, and hot oil can build something greater than the sum of its parts.",
    "the optimal nugget bite is one where crust, meat, and sauce all arrive in the same mouthful.",
    "dinosaur-shaped nuggets taste better because of science. probably.",
    "a nugget box left open overnight is a sad nugget box; seal it or weep.",
)


def random_fact() -> str:
    return random.choice(FACTS)


EIGHT_BALL_ANSWERS = (
    "it is certain.",
    "it is decidedly so.",
    "without a doubt.",
    "yes, definitely.",
    "you may rely on it.",
    "as i see it, yes.",
    "most likely.",
    "outlook good.",
    "yes.",
    "signs point to yes.",
    "reply hazy, try again.",
    "ask again later.",
    "better not tell you now.",
    "cannot predict now.",
    "concentrate and ask again.",
    "don't count on it.",
    "my reply is no.",
    "my sources say no.",
    "outlook not so good.",
    "very doubtful.",
)


async def cmd_nugget(ack, command, client) -> None:
    await ack()
    await post(
        client,
        command["channel_id"],
        f":chicken: *nugget fact:* {random_fact()}",
    )


async def cmd_8ball(ack, command, client) -> None:
    await ack()
    question = (command.get("text") or "").strip()
    answer = random.choice(EIGHT_BALL_ANSWERS)
    head = f":8ball: *{answer}*"
    if question:
        head = f"<@{command['user_id']}> asked: {escape_mrkdwn(question[:200])}\n:8ball: *{answer}*"
    await post(client, command["channel_id"], head)


__all__ = ["EIGHT_BALL_ANSWERS", "FACTS", "cmd_8ball", "random_fact"]
