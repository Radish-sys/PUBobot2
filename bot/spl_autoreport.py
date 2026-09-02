# -*- coding: utf-8 -*-
"""SPL fork: infer a match result from spl_round_stats and finish the match.

Runs on the think loop. For each match sitting in WAITING_REPORT that has a
server recorded in spl_match_servers, pull the rounds that landed on that
server inside the match's time window and tally round wins per bot team.

No player identity is used. The queue is configured with
team_names="Insurgents Security", so the bot's own team names ARE the
factions and the starting orientation is known before the match begins.

Firefight has SwitchTeamsEveryRound=10: rounds 1-10 run on the drafted
orientation, round 11 onward runs swapped. Rather than trusting a round
count (warmup or a restart would offset it), the swap is detected from the
data: when the set of SteamIDs on game team 0 flips to the set that was on
game team 1, the sides swapped. Pure set comparison, no Discord involved.

SHADOW=True logs what it would do and touches nothing. Flip to False to go
live. Manual /report always wins: once a captain reports, the match leaves
active_matches and this stops looking at it.
"""
from collections import OrderedDict

from core.console import log
from core.database import db

import bot

# --- config -----------------------------------------------------------------
ENABLED = True
SHADOW = True           # True = log only, never touch ratings
TICK = 5               # seconds between passes
MATCH_MAX_MINUTES = 90  # hard cap on the round-collection window
WIN_LIMIT = 11          # Firefight WinLimit
ROUND_LIMIT = 21        # Firefight RoundLimit
MIN_MAPPED_ROUNDS = 6   # refuse to report off a handful of rounds

# spl_round_stats.team -> faction. THE one assumption in this module: if the
# scores come out exactly backwards on every match, flip these two.
FACTIONS = {0: "security", 1: "insurgents"}
# ----------------------------------------------------------------------------

_next_tick = 0


async def think(frame_time):
	""" Called from on_think(). Never raises into the event loop. """
	global _next_tick
	if not ENABLED or frame_time < _next_tick:
		return
	_next_tick = frame_time + TICK

	for match in list(bot.active_matches):
		if match.state != match.WAITING_REPORT:
			continue
		try:
			await _process(match)
		except Exception as e:
			log.error(f"spl_autoreport: match {match.id}: {type(e).__name__}: {e}")


async def _process(match):
	result = await infer(match)
	if result is None:
		return
	scores, detail, round_meta = result

	# Written even in shadow mode: it's derived data with no side effects, and
	# having it lets the site be checked before ratings are ever touched.
	await _save_rounds(round_meta)

	if SHADOW:
		log.info(
			f"spl_autoreport[SHADOW]: match {match.id} would report "
			f"{match.teams[0].name} {scores[0]} - {scores[1]} {match.teams[1].name} "
			f"({detail})"
		)
		return

	log.info(f"spl_autoreport: reporting match {match.id} as {scores[0]}-{scores[1]} ({detail})")
	await match.report_scores(bot.SystemContext(match.qc), list(scores))


async def _save_rounds(round_meta):
	"""Store the resolved round window and side mapping for the website.

	Table (create once):

	    CREATE TABLE spl_match_rounds (
	      match_id  INT           NOT NULL,
	      server    VARCHAR(16)   NOT NULL,
	      rt        DECIMAL(12,3) NOT NULL,
	      seq       INT           NOT NULL,
	      t0_team   TINYINT       NOT NULL,
	      winner    TINYINT       NULL,
	      first_id  BIGINT        NOT NULL,
	      PRIMARY KEY (match_id, server, rt)
	    );

	t0_team is which bot team game team 0 was on for that round, so a reader
	never has to know about the swap: a player's team is t0_team when their
	game team is 0, and 1 - t0_team otherwise.
	"""
	if not round_meta:
		return
	try:
		await db.insert_many('spl_match_rounds', round_meta, on_dublicate="ignore")
	except Exception as e:
		# Never let bookkeeping stop a match from reporting.
		log.error(f"spl_autoreport: could not save round map: {type(e).__name__}: {e}")


def _base_mapping(match):
	"""
	game team int -> bot team idx for the FIRST half, straight off the queue's
	configured team names. Returns None if the teams aren't named after
	factions, in which case this module has no business guessing.
	"""
	by_faction = {}
	for team in match.teams[:2]:
		name = (team.name or "").strip().lower()
		for faction in ("security", "insurgents"):
			if faction in name:
				by_faction[faction] = team.idx

	if len(by_faction) != 2:
		return None

	return {game_team: by_faction[faction] for game_team, faction in FACTIONS.items()}


def _rosters(round_rows):
	""" game team -> set of SteamIDs, real players only. """
	out = {0: set(), 1: set()}
	for r in round_rows:
		if r['team'] in (0, 1) and r['steamid'] and r['steamid'] != 'INVALID':
			out[r['team']].add(str(r['steamid']))
	return out


def _sides_swapped(prev, cur):
	"""
	True if game team 0's roster now looks like what was on game team 1.
	Compares overlap both ways so joins and leaves don't fool it. Returns
	None when there isn't enough overlap to tell either way.
	"""
	same = len(cur[0] & prev[0]) + len(cur[1] & prev[1])
	flipped = len(cur[0] & prev[1]) + len(cur[1] & prev[0])
	if same == flipped:
		return None
	return flipped > same


def _round_winner(round_rows):
	""" winning_team for the round, or None if absent/unresolved (127). """
	vals = {r['winning_team'] for r in round_rows if r['winning_team'] in (0, 1)}
	if len(vals) != 1:
		return None
	return vals.pop()


async def infer(match):
	"""
	Returns ((score_team0, score_team1), detail_str) once the match looks
	complete, or None while it's still running / not inferable.
	"""
	base = _base_mapping(match)
	if base is None:
		return None

	srv = await db.fetchone(
		"SELECT server, at FROM spl_match_servers WHERE match_id=%s", (match.id,)
	)
	if not srv:
		return None

	# Window ends at the next match on this server, or the hard cap.
	nxt = await db.fetchone(
		"SELECT MIN(at) AS at FROM spl_match_servers WHERE server=%s AND at > %s",
		(srv['server'], srv['at'])
	)
	# Whichever comes first: the next travel on this server, or the hard cap.
	# Normally the next travel hasn't happened yet and the cap does the work,
	# but if this match is being finalised late -- a restart backlog, or a
	# replay of history -- the later travel row would otherwise let the window
	# swallow every round played since.
	end_clause = ("AND received_at < LEAST("
	              "COALESCE(%s, %s + INTERVAL %s MINUTE), "
	              "%s + INTERVAL %s MINUTE)")
	params = [srv['server'], srv['at'],
	          nxt['at'] if nxt else None, srv['at'], MATCH_MAX_MINUTES,
	          srv['at'], MATCH_MAX_MINUTES]

	rows = await db.fetchall(
		"SELECT id, rt, steamid, team, winning_team FROM spl_round_stats "
		"WHERE server=%s AND received_at >= %s " + end_clause + " "
		"ORDER BY id",
		tuple(params)
	)
	if not rows:
		return None

	# Group by round, keeping first-seen (id) order. rt is a per-session clock
	# that resets when the server restarts, so it cannot be used to order rounds.
	rounds = OrderedDict()
	for r in rows:
		rounds.setdefault(r['rt'], []).append(r)

	scores = [0, 0]
	swapped = False
	swap_at = None
	prev_roster = None
	mapped = skipped = 0
	# Per-round record of what this function worked out, so the website can
	# build a scoreboard by reading facts instead of re-deriving the window
	# and the side swap (and drifting from us when one of them changes).
	round_meta = []

	for seq, (rt, round_rows) in enumerate(rounds.items(), 1):
		roster = _rosters(round_rows)

		if prev_roster is not None and _sides_swapped(prev_roster, roster):
			swapped = not swapped
			swap_at = mapped + 1
		if roster[0] or roster[1]:
			prev_roster = roster

		winning_team = _round_winner(round_rows)

		# which bot team game team 0 was on for THIS round
		t0_team = base[0]
		if swapped:
			t0_team = 1 - t0_team
		round_meta.append(dict(
			match_id=match.id,
			server=srv['server'],
			rt=rt,
			seq=seq,
			t0_team=t0_team,
			winner=winning_team,
			first_id=min(r['id'] for r in round_rows),
		))

		if winning_team is None:
			skipped += 1
			continue

		bot_team = base[winning_team]
		if swapped:
			bot_team = 1 - bot_team

		scores[bot_team] += 1
		mapped += 1

	if mapped < MIN_MAPPED_ROUNDS:
		return None

	# Drawn/unresolved rounds still consume a round against RoundLimit even
	# though nobody scores, so the round cap is tested against every round
	# played, not just the decided ones. Otherwise a match with two draws
	# never reaches 21 mapped rounds and never reports at all.
	played = mapped + skipped
	# Each drawn round lowers the wins needed by one: first to 11, but with
	# one draw it's first to 10, with two it's 9, and so on.
	win_needed = max(1, WIN_LIMIT - skipped)
	if max(scores) < win_needed and played < ROUND_LIMIT:
		return None

	detail = (
		f"{played} rounds ({mapped} decided, {skipped} drawn), "
		f"needed {win_needed}, server {srv['server']}, "
		f"swap {'at round ' + str(swap_at) if swap_at else 'not detected'}"
	)
	return (scores[0], scores[1]), detail, round_meta