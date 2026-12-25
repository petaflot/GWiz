import asyncio
from collections import deque

class AsyncDeque(deque):
	"""
		deque with async iteration and a *blocking* `put()`

		A plain `deque(maxlen=n)` silently drops its oldest item when an item is
		appended while it is full ; `put()` waits for room instead, so producers
		get backpressure and nothing is ever lost. Don't use `append()` directly
		on a bounded AsyncDeque.
	"""
	def __init__(self, *args, wakeup = None, **kwargs):
		"""
			wakeup: optional asyncio.Event set whenever an item is added, so a
			consumer can wait on several deques at once
		"""
		super().__init__(*args, **kwargs)
		self._cond = asyncio.Condition()  # signals both "not empty" and "not full"
		self._stopped = False  # To indicate when the deque is stopped
		self._wakeup = wakeup

	def __aiter__(self):
		return self

	async def __anext__(self):
		async with self._cond:
			while not self and not self._stopped:
				await self._cond.wait()  # Wait until an item is added or stopped
			if self._stopped and not self:
				raise StopAsyncIteration
			item = self.popleft()
			self._cond.notify_all()  # wake producers waiting for room
			return item

	@property
	def full(self):
		return self.maxlen is not None and len(self) >= self.maxlen

	async def put(self, item):
		"""Add an item to the deque (waiting for room if it is full) and notify waiting consumers."""
		async with self._cond:
			while self.full and not self._stopped:
				await self._cond.wait()
			if self.full:
				# stopped while full: dropping is the only option left
				return
			self.append(item)
			self._cond.notify_all()
		if self._wakeup is not None:
			self._wakeup.set()

	async def take(self):
		"""
			pops the oldest item, which must exist (check len() first), and wakes
			producers waiting for room ; never waits for an item
		"""
		async with self._cond:
			item = self.popleft()
			self._cond.notify_all()
			return item

	async def stop(self):
		"""Stop all waiting consumers by notifying them."""
		async with self._cond:
			self._stopped = True
			self._cond.notify_all()

	async def __aenter__(self):
		"""Enter context, returning the deque."""
		return self

	async def __aexit__(self, exc_type, exc_val, exc_tb):
		"""Exit context, ensuring proper cleanup."""
		await self.stop()
