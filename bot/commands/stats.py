__all__ = ['last_game', 'stats', 'top', 'rank', 'leaderboard', 'linksteam', 'forcelink', 'unlink', 'kd']

from time import time
from math import ceil
from nextcord import Member, Embed, Colour

from core.utils import get, find, seconds_to_str, get_nick, discord_table
from core.database import db

import bot


async def last_game(ctx, queue: str = None, player: Member = None, match_id: int = None):
	lg = None

	if match_id:
		lg = await db.select_one(
			['*'], "qc_matches", where=dict(channel_id=ctx.qc.id, match_id=match_id), order_by="match_id", limit=1
		)

	elif queue:
		if queue := find(lambda q: q.name.lower() == queue.lower(), ctx.qc.queues):
			lg = await db.select_one(
				['*'], "qc_matches", where=dict(channel_id=ctx.qc.id, queue_id=queue.id), order_by="match_id", limit=1
			)

	elif player and (member := await ctx.get_member(player)) is not None:
		if match := await db.select_one(
			['match_id'], "qc_player_matches", where=dict(channel_id=ctx.qc.id, user_id=member.id),
			order_by="match_id", limit=1
		):
			lg = await db.select_one(
				['*'], "qc_matches", where=dict(channel_id=ctx.qc.id, match_id=match['match_id'])
			)

	else:
		lg = await db.select_one(
			['*'], "qc_matches", where=dict(channel_id=ctx.qc.id), order_by="match_id", limit=1
		)

	if not lg:
		raise bot.Exc.NotFoundError(ctx.qc.gt("Nothing found"))

	players = await db.select(
		['user_id', 'nick', 'team'], "qc_player_matches",
		where=dict(match_id=lg['match_id'])
	)
	embed = Embed(colour=Colour(0x50e3c2))
	embed.add_field(name=lg['queue_name'], value=seconds_to_str(int(time()) - lg['at']) + " ago")
	if len(team := [p['nick'] for p in players if p['team'] == 0]):
		embed.add_field(name=lg['alpha_name'], value="`" + ", ".join(team) + "`")
	if len(team := [p['nick'] for p in players if p['team'] == 1]):
		embed.add_field(name=lg['beta_name'], value="`" + ", ".join(team) + "`")
	if len(team := [p['nick'] for p in players if p['team'] is None]):
		embed.add_field(name=ctx.qc.gt("Players"), value="`" + ", ".join(team) + "`")
	if lg['ranked']:
		if lg['winner'] is None:
			winner = ctx.qc.gt('Draw')
		else:
			winner = [lg['alpha_name'], lg['beta_name']][lg['winner']]
		embed.add_field(name=ctx.qc.gt("Winner"), value=winner)
	await ctx.reply(embed=embed)


async def stats(ctx, player: Member = None):
	if player:
		if (member := await ctx.get_member(player)) is not None:
			data = await bot.stats.user_stats(ctx.qc.id, member.id)
			target = get_nick(member)
		else:
			raise bot.Exc.NotFoundError(ctx.qc.gt("Specified user not found."))
	else:
		data = await bot.stats.qc_stats(ctx.qc.id)
		target = f"#{ctx.channel.name}"

	embed = Embed(
		title=ctx.qc.gt("Stats for __{target}__").format(target=target),
		colour=Colour(0x50e3c2),
		description=ctx.qc.gt("**Total matches: {count}**").format(count=data['total'])
	)
	for q in data['queues']:
		embed.add_field(name=q['queue_name'], value=str(q['count']), inline=True)

	await ctx.reply(embed=embed)


async def top(ctx, period=None):
	if period in ["day", ctx.qc.gt("day")]:
		time_gap = int(time()) - (60 * 60 * 24)
	elif period in ["week", ctx.qc.gt("week")]:
		time_gap = int(time()) - (60 * 60 * 24 * 7)
	elif period in ["month", ctx.qc.gt("month")]:
		time_gap = int(time()) - (60 * 60 * 24 * 30)
	elif period in ["year", ctx.qc.gt("year")]:
		time_gap = int(time()) - (60 * 60 * 24 * 365)
	else:
		time_gap = None

	data = await bot.stats.top(ctx.qc.id, time_gap=time_gap)
	embed = Embed(
		title=ctx.qc.gt("Top 10 players for __{target}__").format(target=f"#{ctx.channel.name}"),
		colour=Colour(0x50e3c2),
		description=ctx.qc.gt("**Total matches: {count}**").format(count=data['total'])
	)
	for p in data['players']:
		embed.add_field(name=p['nick'], value=str(p['count']), inline=True)
	await ctx.reply(embed=embed)



STEAMID64_RE = __import__('re').compile(r"(7656119\d{10})")
VANITY_RE = __import__('re').compile(r"steamcommunity\.com/id/([A-Za-z0-9_-]+)")
STEAM_API_KEY = ""  # https://steamcommunity.com/dev/apikey ; empty = vanity resolution disabled


async def _resolve_vanity(name):
	""" Resolve a Steam vanity name to a SteamID64 via the Steam Web API. Returns None on any failure. """
	if not STEAM_API_KEY:
		return None
	try:
		import aiohttp
		url = "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/"
		async with aiohttp.ClientSession() as s:
			async with s.get(url, params=dict(key=STEAM_API_KEY, vanityurl=name), timeout=aiohttp.ClientTimeout(total=5)) as r:
				data = await r.json()
		resp = data.get("response", {})
		return resp.get("steamid") if resp.get("success") == 1 else None
	except Exception:
		return None


def _extract_steamid64(text):
	""" Accepts a raw SteamID64 or a steamcommunity.com/profiles/ URL. """
	if not text:
		return None
	m = STEAMID64_RE.search(text)
	return m.group(1) if m else None


async def linksteam(ctx, args: str = None):
	if not args:
		link = await db.select_one(['steamid'], "steam_links", where=dict(user_id=ctx.author.id))
		if link:
			await ctx.reply(f"Your linked SteamID64: `{link['steamid']}`")
		else:
			await ctx.reply(
				"No Steam account linked. Use `!linksteam <SteamID64 or profile URL>`.\n"
				"Find yours at <https://steamcommunity.com/my/> -> the number in the URL, "
				"or <https://steamid.io/>."
			)
		return

	steamid = await _resolve_steam_arg(args)
	if not steamid:
		raise bot.Exc.SyntaxError(
			"Could not resolve that to a SteamID64. Paste the 17-digit ID (starts with 7656119), "
			"your steamcommunity.com/profiles/... URL, or your custom /id/ URL."
		)

	taken = await db.select_one(['user_id'], "steam_links", where=dict(steamid=steamid))
	if taken and taken['user_id'] != ctx.author.id:
		raise bot.Exc.PermissionError(
			"That Steam account is already linked to another Discord user. "
			"If this is an error, contact an admin."
		)

	await db.execute(
		"INSERT INTO steam_links (user_id, steamid) VALUES (%s, %s) "
		"ON DUPLICATE KEY UPDATE steamid = VALUES(steamid)",
		(ctx.author.id, steamid)
	)
	await ctx.success(f"Linked to SteamID64 `{steamid}`. Your in-game stats will now appear on !rank.")


async def _resolve_steam_arg(text):
	""" Shared by linksteam/forcelink: SteamID64, profile URL, or vanity name -> SteamID64 or None. """
	steamid = _extract_steamid64(text)
	if steamid:
		return steamid
	m = VANITY_RE.search(text or "")
	vanity = m.group(1) if m else (text or "").strip().strip("/").split("/")[-1]
	if vanity and __import__('re').fullmatch(r"[A-Za-z0-9_-]{2,32}", vanity):
		return await _resolve_vanity(vanity)
	return None


async def forcelink(ctx, player: Member = None, steam: str = None):
	""" Mod: link or relink another player's Steam account. """
	ctx.check_perms(ctx.Perms.MODERATOR)
	if not player or not steam:
		raise bot.Exc.SyntaxError("Usage: `!forcelink @player <SteamID64 or profile URL>`")
	if (member := await ctx.get_member(player)) is None:
		raise bot.Exc.NotFoundError(ctx.qc.gt("Specified user not found."))

	steamid = await _resolve_steam_arg(steam)
	if not steamid:
		raise bot.Exc.SyntaxError(
			"Could not resolve that to a SteamID64. Paste the 17-digit ID (starts with 7656119), "
			"a steamcommunity.com/profiles/... URL, or a custom /id/ URL."
		)

	note = ""
	taken = await db.select_one(['user_id'], "steam_links", where=dict(steamid=steamid))
	if taken and taken['user_id'] != member.id:
		note = f"\n:warning: Was linked to <@{taken['user_id']}> - that link has been removed."
		await db.delete("steam_links", where=dict(steamid=steamid))

	await db.execute(
		"INSERT INTO steam_links (user_id, steamid) VALUES (%s, %s) "
		"ON DUPLICATE KEY UPDATE steamid = VALUES(steamid)",
		(member.id, steamid)
	)
	await ctx.success(f"Linked {get_nick(member)} to SteamID64 `{steamid}`.{note}")


async def unlink(ctx, player: Member = None):
	""" Mod: remove a player's Steam link. """
	ctx.check_perms(ctx.Perms.MODERATOR)
	if not player:
		raise bot.Exc.SyntaxError("Usage: `!unlink @player`")
	if (member := await ctx.get_member(player)) is None:
		raise bot.Exc.NotFoundError(ctx.qc.gt("Specified user not found."))
	link = await db.select_one(['steamid'], "steam_links", where=dict(user_id=member.id))
	if not link:
		await ctx.reply(f"{get_nick(member)} has no Steam account linked.")
		return
	await db.delete("steam_links", where=dict(user_id=member.id))
	await ctx.success(f"Removed {get_nick(member)}'s link to `{link['steamid']}`.")



SPL_WEB = "https://splstats.net"

# Pretty names for weapon class strings from spl_weapon_kills.
# Anything unmapped falls back to the raw name with prefixes stripped.
WEAPON_PRETTY = {
	"WCXSPEARTL": "WCX",
	"CombatKnife": "Combat Knife",
	"Character_Player": "Other",
}


def _pretty_weapon(cls):
	""" 'BP_Firearm_M4A1_C' -> 'M4A1', 'BP_Projectile_M67_C' -> 'M67 (grenade)' """
	name = cls
	tag = ""
	for prefix in ("BP_Firearm_", "BP_Melee_", "BP_Projectile_", "BP_Character_", "BP_"):
		if name.startswith(prefix):
			name = name[len(prefix):]
			if prefix == "BP_Projectile_":
				tag = " (grenade)"
			break
	if name.endswith("_C"):
		name = name[:-2]
	return WEAPON_PRETTY.get(name, name) + tag


async def kd(ctx, player: Member = None, career: bool = False):
	""" Combat stats readout for yourself or another player.

	Defaults to the current season (rounds played since this channel's last
	/stats_reset). Pass career=True for lifetime stats across all seasons.
	spl_round_stats/spl_weapon_kills are populated externally by the game server
	and aren't scoped to a channel, so "season" here is approximated as
	"since this channel's season last reset" - it's the best available proxy
	on a table this bot doesn't itself own.
	"""
	target = ctx.author if not player else await ctx.get_member(player)
	if target is None:
		raise bot.Exc.NotFoundError("Specified user not found.")
	link = await db.select_one(['steamid'], "steam_links", where=dict(user_id=target.id))
	if not link:
		if target.id == ctx.author.id:
			await ctx.reply("No Steam account linked. Use `/linksteam` first.")
		else:
			await ctx.reply(f"{get_nick(target)} has no Steam account linked.")
		return

	season_started_at = None if career else await bot.stats.season_started_at(ctx.qc.id)
	# rt is a per-session round clock that resets when the game server restarts, not a
	# real timestamp - comparing it against season_started_at (a Unix epoch time) never
	# reliably matches. received_at is the actual wall-clock column, already established
	# as correct for this exact purpose in spl_autoreport.py.
	since_clause = " AND received_at>=FROM_UNIXTIME(%s)" if season_started_at else ""
	since_args = (season_started_at,) if season_started_at else ()

	row = await db.fetchone(
		"SELECT COUNT(*) rounds, COALESCE(SUM(kills),0) k, COALESCE(SUM(deaths),0) d, "
		"COALESCE(SUM(assists),0) a, COALESCE(SUM(headshots),0) hs, "
		"COALESCE(SUM(obj_captured),0) obj, COALESCE(SUM(score),0) sc, "
		"COALESCE(SUM(melee_kills),0) mk, COALESCE(SUM(explosive_kills),0) ex, "
		"COALESCE(SUM(door_breach_kills),0) db, COALESCE(SUM(weapon_pickup_kills),0) wp, "
		"COALESCE(SUM(team_kills),0) tk, COALESCE(SUM(suicides),0) su "
		f"FROM spl_round_stats WHERE steamid=%s AND team IN (0,1){since_clause}",
		(link['steamid'], *since_args)
	)
	scope = "career" if career else "this season"
	if not row or not row['rounds']:
		await ctx.reply(f"No in-game rounds recorded yet ({scope}).")
		return
	# Note: spl_weapon_kills isn't confirmed to carry a comparable timestamp
	# column in this codebase (it's populated by the same external pipeline as
	# spl_round_stats, whose schema lives outside this repo), so the weapon
	# breakdown below is always career/lifetime for now, independent of the
	# season filter applied above.
	weps = await db.fetchall(
		"SELECT weapon, COUNT(*) c FROM spl_weapon_kills "
		"WHERE steamid=%s GROUP BY weapon ORDER BY c DESC LIMIT 3",
		(link['steamid'],)
	)
	ratio = round(row['k'] / max(row['d'], 1), 2)
	hs_pct = round(100 * row['hs'] / max(row['k'], 1))
	embed = Embed(
		title=f"__{get_nick(target)}__ — combat stats ({scope})",
		url=f"{SPL_WEB}/player/{link['steamid']}",
		colour=Colour(0xE67E22)
	)
	if season_started_at:
		embed.add_field(name="Season started", value=f"<t:{season_started_at}:R>", inline=True)
	embed.add_field(name="Rounds", value=str(row['rounds']))
	embed.add_field(name="K / D / A", value=f"{row['k']} / {row['d']} / {row['a']}")
	embed.add_field(name="K/D", value=str(ratio))
	embed.add_field(name="Headshots", value=f"{row['hs']} ({hs_pct}%)")
	embed.add_field(name="Objectives", value=str(row['obj']))
	embed.add_field(name="Score", value=f"{row['sc']:,}")
	embed.add_field(
		name="Kill Breakdown",
		value=f"Melee: **{row['mk']}** | Explosive: **{row['ex']}** | "
		      f"Door Breach: **{row['db']}** | Weapon Pickup: **{row['wp']}**",
		inline=False
	)
	embed.add_field(name="Team Kills", value=str(row['tk']))
	embed.add_field(name="Suicides", value=str(row['su']))
	if hasattr(target, 'display_avatar'):
		embed.set_thumbnail(url=target.display_avatar.url)
	if weps:
		embed.add_field(
			# always career/lifetime regardless of the `scope` toggle above - see note where weps is queried
			name="Top Weapons (career)",
			value="\n".join(f"{_pretty_weapon(w['weapon'])} — **{w['c']}**" for w in weps),
			inline=False
		)
	embed.set_footer(text="splstats.net — full history, weapons, and charts")
	await ctx.reply(embed=embed)


async def rank(ctx, player: Member = None):
	target = ctx.author if not player else await ctx.get_member(player)
	if not target:
		raise bot.Exc.SyntaxError(ctx.qc.gt("Specified user not found."))

	data = await ctx.qc.get_lb()
	# Figure out leaderboard placement
	if p := find(lambda i: i['user_id'] == target.id, data):
		place = data.index(p) + 1
	else:
		data = await db.select(
			['user_id', 'rating', 'deviation', 'channel_id', 'wins', 'losses', 'draws', 'is_hidden', 'streak'],
			"qc_players",
			where={'channel_id': ctx.qc.rating.channel_id}
		)
		p = find(lambda i: i['user_id'] == target.id, data)
		place = "?"

	if p:
		# url=None renders a plain title, so unlinked players degrade cleanly
		slink = await db.select_one(['steamid'], "steam_links", where=dict(user_id=target.id))
		embed = Embed(
			title=f"__{get_nick(target)}__",
			url=f"{SPL_WEB}/player/{slink['steamid']}" if slink else None,
			colour=Colour(0x7289DA)
		)
		embed.add_field(name="№", value=f"**{place}**", inline=True)
		embed.add_field(name=ctx.qc.gt("Matches"), value=f"**{(p['wins'] + p['losses'] + p['draws'])}**", inline=True)
		if p['rating']:
			embed.add_field(name=ctx.qc.gt("Rank"), value=f"**{ctx.qc.rating_rank(p['rating'])['rank']}**", inline=True)
			embed.add_field(name=ctx.qc.gt("Rating"), value=f"**{p['rating']}**±{p['deviation']}")
		else:
			embed.add_field(name=ctx.qc.gt("Rank"), value="**〈?〉**", inline=True)
			embed.add_field(name=ctx.qc.gt("Rating"), value="**?**")
		embed.add_field(
			name="W/L/D/S",
			value="**{wins}**/**{losses}**/**{draws}**/**{streak}**".format(**p),
			inline=True
		)
		embed.add_field(name=ctx.qc.gt("Winrate"), value="**{}%**\n\u200b".format(
			int(p['wins'] * 100 / (p['wins'] + p['losses'] or 1))
		), inline=True)
		if target.display_avatar:
			embed.set_thumbnail(url=target.display_avatar.url)

		changes = await db.select(
			('at', 'rating_change', 'match_id', 'reason'),
			'qc_rating_history', where=dict(user_id=target.id, channel_id=ctx.qc.rating.channel_id),
			order_by='id', limit=5
		)
		if len(changes):
			embed.add_field(
				name=ctx.qc.gt("Last changes:"),
				value="\n".join(("\u200b \u200b **{change}** \u200b | {ago} ago | {reason}{match_id}".format(
					ago=seconds_to_str(int(time() - c['at'])),
					reason=c['reason'],
					match_id=f"(__{c['match_id']}__)" if c['match_id'] else "",
					change=("+" if c['rating_change'] >= 0 else "") + str(c['rating_change'])
				) for c in changes))
			)
		await ctx.reply(embed=embed)

	else:
		raise bot.Exc.ValueError(ctx.qc.gt("No rating data found."))


async def leaderboard(ctx, page: int = 1):
	page = (page or 1) - 1

	data = await ctx.qc.get_lb()
	pages = ceil(len(await ctx.qc.get_lb())/10)
	data = data[page * 10:(page + 1) * 10]
	if not len(data):
		raise bot.Exc.NotFoundError(ctx.qc.gt("Leaderboard is empty."))

	if ctx.qc.cfg.emoji_ranks:  # display as embed message
		embed = Embed(title=f"Leaderboard - page {page+1} of {pages}", colour=Colour(0x7289DA))
		embed.add_field(
			name="Nickname",
			value="\n".join((
				f'**{(page*10)+n+1}** ' + data[n]['nick'].strip()[:14]
				for n in range(len(data))
			)),
			inline=True
		)
		embed.add_field(
			name="W / L / D",
			value="\n".join((
				f"**{row['wins']}** / **{row['losses']}** / **{row['draws']}** (" +
				str(int(row['wins'] * 100 / ((row['wins'] + row['losses']) or 1))) + "%)"
				for row in data
			)),
			inline=True
		)
		embed.add_field(
			name="Rating",
			value="\n".join((
				ctx.qc.rating_rank(row['rating'])['rank'] + f" **{row['rating']}**"
				for row in data
			)),
			inline=True
		)
		await ctx.reply(embed=embed)
		return

	# display as md table
	await ctx.reply(
		discord_table(
			["№", "Rating〈Ξ〉", "Nickname", "Matches", "W/L/D"],
			[[
				(page * 10) + (n + 1),
				str(data[n]['rating']) + ctx.qc.rating_rank(data[n]['rating'])['rank'],
				data[n]['nick'].strip(),
				int(data[n]['wins'] + data[n]['losses'] + data[n]['draws']),
				"{0}/{1}/{2} ({3}%)".format(
					data[n]['wins'],
					data[n]['losses'],
					data[n]['draws'],
					int(data[n]['wins'] * 100 / ((data[n]['wins'] + data[n]['losses']) or 1))
				)
			] for n in range(len(data))]
		)
	)
