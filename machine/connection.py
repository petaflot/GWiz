# vim: number noet ts=4
"""
	machines GWiz talks to

	Every machine turns what it receives into events, read with
	`async for event in machine.receive()`:
		('ack', key, reply)		the command `submit()` returned `key` for was acknowledged
		('line', reply)			anything else the machine said (temperatures, echo:, ...)
		('lost', [key, ...])	commands whose 'ok' will never come
		('status', text)		messages from the host side (gp, connection state, ...)
		('ready', None)			connected, commands can be sent
		('disconnected', text)

	Commands go through `submit(data, urgent)`, which returns a key (or None if
	the command could not be sent). Commands on one channel are acknowledged in
	order ; `channel(urgent)` names the channel, `window_for(channel)` says how
	many commands may be waiting for their 'ok' on it.
"""
import asyncio
import logging
import socket
import threading
from collections import deque, OrderedDict

try:
	import serial
except ImportError:
	serial = None

try:
	from trackers import MessageTracker
except ImportError:
	# trackers/__init__.py links to esp-wifi-io/tracker.py, which may not be there
	class MessageTracker:
		def __init__(self, uuid, name = None, **kwargs):
			self.uuid = uuid
			self.name = name if name is not None else str(uuid)

from .marlin import parse_advanced_ok

logger = logging.getLogger('stderrLogger')


class Machine(MessageTracker):
	MIN_WINDOW = 5	# commands waiting for their 'ok' when the machine's buffer size is unknown

	def __init__(self, uuid, name = None):
		super().__init__(uuid, name=name)
		self._events = asyncio.Queue()

	def _event(self, *event):
		self._events.put_nowait(event)

	async def receive(self):
		while True:
			yield await self._events.get()

	async def connect(self):
		self._event('ready', None)

	async def close(self):
		pass

	async def send(self, data0, data1 = None, data2 = None, recipients = None, metadata = None):
		return self.submit(data0, urgent=bool(metadata and metadata.get('urgent')))

	def submit(self, data, urgent = False):
		raise NotImplementedError

	def channel(self, urgent = False):
		return 'main'

	def window_for(self, channel):
		return self.MIN_WINDOW

	def can_send(self, channel):
		return True

	def is_control(self, cmd):
		""" commands meant for the host program rather than the machine (see TcpMachine) """
		return False

	def control(self, word):
		pass


class SerialMachine(Machine):
	""" a Marlin machine on a serial port """
	def __init__(self, uuid, port, baudrate, name = None, **kwargs):
		super().__init__(uuid, name=name)
		self.port = port
		self.baudrate = baudrate
		self.conn = None
		self._inflight = deque()	# keys of commands waiting for their 'ok', oldest first
		self._counter = 0
		self._max_b = 0
		self._lost_connection = False

	async def connect(self):
		if serial is None:
			raise RuntimeError("module 'pyserial' is required")
		self.conn = serial.Serial(self.port, self.baudrate, timeout=1)
		threading.Thread(target=self._reader, args=(asyncio.get_running_loop(),), name=f'serial {self.port}', daemon=True).start()
		self._event('ready', None)

	def _reader(self, loop):
		# blocking reads stay in this thread ; lines are handled in the event loop
		while True:
			try:
				raw = self.conn.readline()
			except Exception as e:
				loop.call_soon_threadsafe(self._disconnected, f"serial port {self.port}: {e}")
				return
			if raw:
				loop.call_soon_threadsafe(self._on_line, raw)

	def _disconnected(self, text):
		self._lost_connection = True
		self._event('disconnected', text)

	def _on_line(self, raw):
		reply = raw.decode(errors='replace').strip()
		if not reply:
			return
		if reply.startswith('ok'):
			_, b = parse_advanced_ok(reply)
			if b is not None and b > self._max_b:
				self._max_b = b
			self._event('ack', self._inflight.popleft() if self._inflight else None, reply)
		else:
			if reply == 'start' and self._inflight:
				# the machine (re)started: what it had in its buffer is gone
				self._event('lost', list(self._inflight))
				self._inflight.clear()
			self._event('line', reply)

	def window_for(self, channel):
		# B from ADVANCED_OK is the number of free slots in the machine's command buffer
		return max(self.MIN_WINDOW, self._max_b)

	def can_send(self, channel):
		return self.conn is not None and not self._lost_connection

	def submit(self, data, urgent = False):
		if not self.can_send('main'):
			return None
		self._counter += 1
		self._inflight.append(self._counter)
		self.conn.write(data.rstrip(b'\r\n') + b'\n')
		return self._counter

	async def close(self):
		if self.conn is not None:
			self.conn.close()


class TcpMachine(Machine):
	"""
		a machine driven by `gp` on another host (see the TCP protocol in gp)

		- urgent commands (typed by the user) go to the control port: gp sends them
		  ahead of queued print lines
		- print lines go to the stream port, many can be in flight (gp's read-ahead
		  absorbs network stalls) ; after a reconnection the lines gp did not get are
		  sent again
		- machine replies are read from the control connection only (gp sends them
		  to every client)
	"""
	URGENT_WINDOW = 16
	CONTROL_WORDS = ('go', 'pause', 'hot', 'info', 'ping')
	RETRY_DELAY = 2

	def __init__(self, uuid, host, port = 7000, stream_port = 7001, window = 2000, name = None, **kwargs):
		super().__init__(uuid, name=name)
		self.host = host
		self.port = port
		self.stream_port = stream_port
		self.stream_window = window
		self._ctl = None			# StreamWriter of the control connection
		self._stream = None			# StreamWriter of the stream connection
		self._ctl_id = None			# client id gp gave the control connection
		self._ctl_sent = 0			# commands sent on the current control connection
		self._stream_next = None	# number gp will give the next stream line
		self._unacked = OrderedDict()	# stream line number -> data, kept for resending
		self._ours = set()			# tags of commands waiting for their 'ok'
		self._ready = False
		self._tasks = []

	async def connect(self):
		self._tasks = [asyncio.create_task(self._keep_connected(kind)) for kind in ('control', 'stream')]

	async def close(self):
		for task in self._tasks:
			task.cancel()

	async def _keep_connected(self, kind):
		port = self.port if kind == 'control' else self.stream_port
		complained = False
		while True:
			try:
				reader, writer = await asyncio.open_connection(self.host, port)
			except OSError as e:
				if not complained:
					self._event('status', f"gp {kind} port {self.host}:{port}: {e} ; retrying every {self.RETRY_DELAY}s")
					complained = True
				await asyncio.sleep(self.RETRY_DELAY)
				continue
			complained = False
			try:
				writer.get_extra_info('socket').setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
			except (AttributeError, OSError):
				pass
			try:
				async for raw in reader:
					self._on_line(kind, writer, raw.decode('utf8', 'replace').rstrip('\r\n'))
			except (OSError, ValueError) as e:
				logger.info(f"gp {kind} connection: {e}")
			finally:
				if kind == 'control':
					self._ctl = None
				elif self._stream is writer:
					self._stream = None
				writer.close()
			self._event('status', f"lost gp {kind} connection ; reconnecting")
			await asyncio.sleep(self.RETRY_DELAY)

	def _on_line(self, kind, writer, line):
		if line.startswith('#gp hello'):
			fields = dict(kv.split('=', 1) for kv in line.split()[2:] if '=' in kv)
			if kind == 'control':
				self._ctl, self._ctl_id, self._ctl_sent = writer, fields.get('client'), 0
			else:
				self._stream_hello(writer, int(fields.get('lines_received', 0)))
			self._event('status', f"gp {kind} connection established ({self.host})")
			if not self._ready and self._ctl is not None and self._stream_next is not None:
				self._ready = True
				self._event('ready', None)
			return
		if line.startswith(('#gp busy', '#gp dropped')):
			self._event('status', f"gp ({kind}): {line[4:]}")
			return
		if kind != 'control':
			return	# everything else is broadcast to every client: read it once
		if line.startswith('#gp resync'):
			# '#gp resync: 2 acks lost (@S12 @I3.4)'
			tags = [t[1:] for t in line.rsplit('(', 1)[-1].rstrip(')').split() if t.startswith('@')]
			mine = [t for t in tags if t in self._ours]
			for tag in mine:
				self._forget(tag)
			if mine:
				self._event('lost', mine)
			self._event('status', line[4:])
		elif line.startswith('#gp '):
			self._event('status', line[4:])
		elif line.startswith('<ok'):
			reply, sep, tag = line[1:].rpartition(' @')
			if not sep:
				reply, tag = line[1:], '-'
			if tag in self._ours:
				self._forget(tag)
				self._event('ack', tag, reply)
			elif reply.startswith('ok T:'):
				self._event('line', reply[3:])	# temperatures asked for by someone else
		elif line.startswith('<'):
			self._event('line', line[1:])

	def _stream_hello(self, writer, received):
		self._stream = writer
		if self._stream_next is None:
			self._stream_next = received + 1
		elif self._unacked and min(self._unacked) > received + 1:
			# gp got fewer lines than it already acknowledged: it was restarted
			lost = [f"S{n}" for n in self._unacked]
			for tag in lost:
				self._ours.discard(tag)
			self._unacked.clear()
			self._stream_next = received + 1
			self._event('status', f"gp was restarted: {len(lost)} unacknowledged print lines dropped")
			self._event('lost', lost)
		elif not self._unacked:
			self._stream_next = received + 1
		else:
			missing = [n for n in self._unacked if n > received]
			for n in missing:
				writer.write(self._unacked[n])
			if missing:
				self._event('status', f"sent {len(missing)} print lines again (gp got {received})")

	def _forget(self, tag):
		self._ours.discard(tag)
		if tag.startswith('S'):
			self._unacked.pop(int(tag[1:]), None)

	def channel(self, urgent = False):
		return 'I' if urgent else 'S'

	def window_for(self, channel):
		return self.URGENT_WINDOW if channel == 'I' else self.stream_window

	def can_send(self, channel):
		if channel == 'I':
			return self._ctl is not None
		# print lines can be numbered (and queued for resending) once gp's numbering is known
		return self._stream_next is not None

	def is_control(self, cmd):
		return cmd in self.CONTROL_WORDS or cmd.startswith(('buffsize=', 'resume_on_crash:'))

	def control(self, word):
		if self._ctl is not None:
			self._ctl.write(word.encode() + b'\n')

	def submit(self, data, urgent = False):
		data = data.rstrip(b'\r\n') + b'\n'
		if urgent:
			if self._ctl is None:
				return None
			self._ctl_sent += 1
			tag = f"I{self._ctl_id}.{self._ctl_sent}"
			self._ctl.write(data)
		else:
			if self._stream_next is None:
				return None
			n = self._stream_next
			self._stream_next += 1
			tag = f"S{n}"
			self._unacked[n] = data
			if self._stream is not None:
				self._stream.write(data)
		self._ours.add(tag)
		return tag
