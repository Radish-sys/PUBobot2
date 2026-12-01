# -*- coding: utf-8 -*-
import random
import bot
from nextcord import ui, ButtonStyle
from nextcord.errors import DiscordException

from core.utils import join_and
from core.console import log


class MapVoteView(ui.View):
	""" SPL: the "Vote for map" button on the check-in message. """

	def __init__(self, check_in):
		super().__init__(timeout=None)
		self.ci = check_in

	@ui.button(label="Vote for map", emoji="🗳️", style=ButtonStyle.blurple)
	async def vote(self, button, interaction):
		ci = self.ci
		if ci.m.state != ci.m.CHECK_IN or ci.message is None:
			return await interaction.response.send_message("This check-in is over.", ephemeral=True)
		if interaction.user.id not in [p.id for p in ci.m.players]:
			return await interaction.response.send_message("You're not in this match.", ephemeral=True)
		await interaction.response.send_message(
			"Pick a map. Only you can see this, and voting checks you in.",
			view=MapPickView(ci, interaction.user.id), ephemeral=True
		)


class MapPickView(ui.View):
	""" Ephemeral map buttons, only the voter sees them. One button per map so
	all candidates are visible at once (a dropdown only shows ~5 before scrolling). """

	def __init__(self, check_in, voter_id=None):
		super().__init__(timeout=120)
		self.ci = check_in
		per_row = 3 if len(check_in.maps) <= 6 else 5
		for i, name in enumerate(check_in.maps):
			mine = voter_id in check_in.map_votes[i]  # highlight the map you already voted for
			btn = ui.Button(label=name[:80], style=ButtonStyle.blurple if mine else ButtonStyle.grey, row=i // per_row)
			btn.callback = self._make_cb(i)
			self.add_item(btn)

	def _make_cb(self, idx):
		async def cb(interaction):
			await self.picked(interaction, idx)
		return cb

	async def picked(self, interaction, idx):
		ci = self.ci
		if ci.m.state != ci.m.CHECK_IN:
			return await interaction.response.edit_message(content="This check-in is over.", view=None)
		await interaction.response.edit_message(
			content=f"Voted for **{ci.maps[idx]}**. You can vote again to change it.", view=None
		)
		member = next((p for p in ci.m.players if p.id == interaction.user.id), None)
		if member is not None:
			await ci.cast_vote(member, idx)


class CheckIn:

	READY_EMOJI = "☑"
	NOT_READY_EMOJI = "⛔"
	INT_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6⃣", "7⃣", "8⃣", "9⃣"]

	def __init__(self, match, timeout):
		self.m = match
		self.timeout = timeout
		self.allow_discard = self.m.cfg['check_in_discard']
		self.discard_immediately = self.m.cfg['check_in_discard_immediately']
		self.ready_players = set()
		self.discarded_players = set()
		self.message = None
		self.vote_view = None
		self.finished = False

		for p in (p for p in self.m.players if p.id in bot.auto_ready.keys()):
			self.ready_players.add(p)

		if len(self.m.cfg['maps']) > 1 and self.m.cfg['vote_maps']:
			self.maps = self.m.random_maps(
				self.m.cfg['maps'], self.m.cfg['vote_maps'], self.m.queue.last_maps, self.m.cfg['map_pools'],
				counts=self.m.cfg.get('map_pool_counts')
			)
			self.map_votes = [set() for i in self.maps]
		else:
			self.maps = []
			self.map_votes = []


		if self.timeout:
			self.m.states.append(self.m.CHECK_IN)



	async def think(self, frame_time):
		if frame_time > self.m.start_time + self.timeout:
			ctx = bot.SystemContext(self.m.qc)
			if self.allow_discard:
				await self.abort_timeout(ctx)
			else:
				await self.finish(ctx)

	async def start(self, ctx):
		text = f"!spawn message {self.m.id}"
		self.message = await ctx.channel.send(text)

		emojis = [self.READY_EMOJI, '🔸', self.NOT_READY_EMOJI] if self.allow_discard else [self.READY_EMOJI]
		if len(self.maps):
			self.vote_view = MapVoteView(self)
			try:
				await self.message.edit(view=self.vote_view)
			except DiscordException:
				pass
		try:
			for emoji in emojis:
				await self.message.add_reaction(emoji)
		except DiscordException:
			pass
		bot.waiting_reactions[self.message.id] = self.process_reaction
		await self.refresh(ctx)

	async def refresh(self, ctx):
		not_ready = list(filter(lambda m: m not in self.ready_players, self.m.players))

		if len(self.discarded_players) and len(self.discarded_players) == len(not_ready):
			if self.message:
				bot.waiting_reactions.pop(self.message.id, None)
				try:
					await self.message.delete()
				except DiscordException:
					pass

			# all not ready players discarded check in
			self._stop_view()
			await ctx.notice('\n'.join((
				self.m.gt("{member} has aborted the check-in.").format(
					member=', '.join([m.mention for m in self.discarded_players])
				),
				self.m.gt("Reverting {queue} to the gathering stage...").format(queue=f"**{self.m.queue.name}**")
			)))

			bot.active_matches.remove(self.m)
			await self.m.queue.revert(
				ctx,
				list(self.discarded_players),
				[m for m in self.m.players if m not in self.discarded_players]
			)
			return

		if len(not_ready):
			try:
				await self.message.edit(content=None, embed=self.m.embeds.check_in(not_ready))
			except DiscordException:
				pass
		else:
			await self.finish(ctx)

	def _stop_view(self):
		if self.vote_view:
			self.vote_view.stop()

	async def finish(self, ctx):
		# a vote from the button can land while this is mid-await
		if self.finished:
			return
		self.finished = True
		self._stop_view()
		bot.waiting_reactions.pop(self.message.id)
		self.ready_players = set()
		if len(self.maps):
			order = list(range(len(self.maps)))
			random.shuffle(order)
			# SPL: ties go to the better pool, ranked by the order pools are listed in
			# "Map pool counts" (e.g. good > untagged > joke). Same pool = coin flip
			# (the shuffle above). Unlisted pools rank last.
			listed = list((self.m.cfg.get('map_pool_counts') or {}).keys())
			pools = self.m.cfg.get('map_pools') or {}

			def pool_rank(n):
				pool = (pools.get(self.maps[n]) or '').lower()
				return len(listed) - listed.index(pool) if pool in listed else 0

			order.sort(key=lambda n: (len(self.map_votes[n]), pool_rank(n)), reverse=True)
			self.m.maps = [self.maps[n] for n in order[:self.m.cfg['map_count']]]
			# SPL: revealed on the draft/start embeds; everyone is locked in by now
			self.m.vote_tally = [(self.maps[n], len(self.map_votes[n])) for n in order]
			log.info(f"[mapvote] match {self.m.id} -> {', '.join(self.m.maps)} | " + self.tally_text().replace("\n", " | "))
		await self.message.delete()

		for p in (p for p in self.m.players if p.id in bot.auto_ready.keys()):
			bot.auto_ready.pop(p.id)

		await self.m.next_state(ctx)

	def tally_text(self):
		names = {p.id: p.display_name if hasattr(p, "display_name") else str(p.id) for p in self.m.players}
		order = sorted(range(len(self.maps)), key=lambda n: len(self.map_votes[n]), reverse=True)
		lines = []
		for n in order:
			voters = ", ".join(names.get(uid, str(uid)) for uid in self.map_votes[n]) or "-"
			lines.append(f"**{self.maps[n]}**: {len(self.map_votes[n])} ({voters})")
		voted = set().union(*self.map_votes) if self.map_votes else set()
		missing = [names[p.id] for p in self.m.players if p.id not in voted]
		lines.append(f"Not voted: {', '.join(missing) or '-'}")
		return "\n".join(lines)

	async def cast_vote(self, member, idx):
		""" One vote per player, replaced on revote. Voting also checks you in. """
		if self.m.state != self.m.CHECK_IN:
			return
		for votes in self.map_votes:
			votes.discard(member.id)
		self.map_votes[idx].add(member.id)
		self.discarded_players.discard(member)
		self.ready_players.add(member)
		await self.refresh(bot.SystemContext(self.m.queue.qc))

	async def process_reaction(self, reaction, user, remove=False):
		if self.m.state != self.m.CHECK_IN or user not in self.m.players:
			return

		if str(reaction) == self.READY_EMOJI:
			if remove:
				self.ready_players.discard(user)
			else:
				self.discarded_players.discard(user)
				self.ready_players.add(user)
			await self.refresh(bot.SystemContext(self.m.queue.qc))

		elif str(reaction) == self.NOT_READY_EMOJI and self.allow_discard:
			if self.discard_immediately:
				return await self.abort_member(bot.SystemContext(self.m.queue.qc), user)
			return await self.discard_member(bot.SystemContext(self.m.queue.qc), user)

	async def set_ready(self, ctx, member, ready):
		if self.m.state != self.m.CHECK_IN:
			raise bot.Exc.MatchStateError(self.m.gt("The match is not on the check-in stage."))
		if ready:
			self.ready_players.add(member)
			self.discarded_players.discard(member)
			await self.refresh(ctx)
		elif not ready:
			if not self.allow_discard:
				raise bot.Exc.PermissionError(self.m.gt("Discarding check-in is not allowed."))
			if self.discard_immediately:
				return await self.abort_member(ctx, member)
			return await self.discard_member(ctx, member)

	async def discard_member(self, ctx, member):
		self.ready_players.discard(member)
		self.discarded_players.add(member)
		await self.refresh(ctx)

	async def abort_member(self, ctx, member):
		self._stop_view()
		bot.waiting_reactions.pop(self.message.id)
		await self.message.delete()
		await ctx.notice("\n".join((
			self.m.gt("{member} has aborted the check-in.").format(member=f"<@{member.id}>"),
			self.m.gt("Reverting {queue} to the gathering stage...").format(queue=f"**{self.m.queue.name}**")
		)))

		bot.active_matches.remove(self.m)
		await self.m.queue.revert(ctx, [member], [m for m in self.m.players if m != member])

	async def abort_timeout(self, ctx):
		self._stop_view()
		not_ready = [m for m in self.m.players if m not in self.ready_players]
		if self.message:
			bot.waiting_reactions.pop(self.message.id, None)
			try:
				await self.message.delete()
			except DiscordException:
				pass

		bot.active_matches.remove(self.m)

		await ctx.notice("\n".join((
			self.m.gt("{members} was not ready in time.").format(members=join_and([m.mention for m in not_ready])),
			self.m.gt("Reverting {queue} to the gathering stage...").format(queue=f"**{self.m.queue.name}**")
		)))

		await self.m.queue.revert(ctx, not_ready, list(self.ready_players))