#!/usr/bin/env python

# TODO: maybe get rid of BUFFSIZE altogether (forget increment/decrement), and test BUFFER_DEBUG['B'] instead in main()? BUFFSIZE_INIT is required when 'wait' messages are received (and can be renamed to BUFFSIZE)
# 2025-07-01 22:33:22,185:GWiz:ERROR:ValueError: could not extract 'B' from ['P0', 'B3wait']

# TODO: use "estimated printing time" (read gcode file from end!, or patch prusa slicer)
# TODO: don't use 'GWiz' prefix in log!
# TODO: check commands are valid before sending them!

# TCP protocol (see README.md):
# - control port (7000): `go`, `pause`, `hot`, `info`, `ping`, `buffsize=<int>` or G-code
#   that is sent to the machine right away, ahead of file/stream lines
# - stream port (7001): G-code lines that go through the same buffer accounting as
#   files ; only one stream client at a time ; reading stops while the read-ahead
#   queue is full (TCP backpressure)
# - both ports receive every machine line as `<line` ; 'ok' lines carry the tag of the
#   command they acknowledge: `<ok P15 B3 @S123` (stream line 123), `@I<client>.<n>`
#   (n-th command of a control client), `@F<n>` (file line n) or `@-` (unknown) ;
#   messages from gp itself start with `#gp `

# ##########################################################################################
# HARDWARE TESTS REQUIRED: the changes of 2026-12 (TCP stream, event-driven serial I/O,
# no more 15 ms pause per line) were only tested against a simulated Marlin, never on a
# printer. Before trusting a long print, go through "HARDWARE TESTS REQUIRED" in README.md.
# ##########################################################################################

WAITING_FOR_SO_LONG=0

import asyncio
import re
import socket
import threading
import serial
from collections import deque
import logging
import logging.config
from sys import exit
logging.config.fileConfig(fname='logging.ini', disable_existing_loggers=False)
logger = logging.getLogger('stderrLogger')

from time import sleep	# TODO cleanup! see BUFFER_EMPTY_WAIT

# TODO allow overring these values in printer config (configs/*.conf)
PORT_AUTODETECT = '/dev/ttyACM', '/dev/ttyUSB'	# TODO not used
SERIAL_TIMEOUT = 10	# TODO not used
BUFFER_FULL_WAIT = .01	# This will depend on prints... for a lot of details, lower this value
BUFFER_EMPTY_WAIT = .5	# in case buffer count goes wrong and printer sends "wait" signals
# set this to the queue size if ADVANCED_OK is not set, else False
ADVANCED_OK_WORKAROUND = False
MAX_QUEUE_LEN = 25

BUFFER_DEBUG = {'P': None, 'B': None, 'Pstarve': 0}
# gets set to True when the last command has been ACKed
WAIT_AND_QUIT = False
# current buffer usage
# None: machine not ready
# int: free slots
# False: waiting for completion of terminating M400
# True: will call exit() soon
BUFFSIZE = None
BUFFSIZE_INIT = None
# None: print not started (M77)
# True: print started (M75)
# False: print paused (M76)
PRINT_STARTED = None
INHIBIT_FILE_SEND = True
MACHINE_IS_HEATING = None
PING_ENABLED = True
# NOTE: there used to be a 15 ms pause (AIO_SLEEP_DELAY) after every line, needed only
# because serial_write() polled its queues ; it capped gp at ~50 commands/s (planner
# starvation on short segments). Everything is event-driven now, see HARDWARE TESTS.
WRITER_WAKEUP = asyncio.Event()	# something may be ready for serial_write()
SLOT_FREED = asyncio.Event()	# an 'ok' gave a machine buffer slot back
LAST_KNOWN_Z, LAST_GCODE_LINE, START_AT_LINE = None, None, None

TCP_PORT = 7000			# control channel
STREAM_PORT = 7001		# G-code stream channel
READAHEAD = 4000		# stream lines buffered on this side (--readahead) ; sized for Wi-Fi stalls
OUTBOX_LEN = 1000		# replies queued per TCP client before dropping (not the client, the replies)
RESUME_WINDOW = 256		# last sent lines kept in memory and dumped on serial failure
RESUME_WINDOW_FILE = 'log/gp_resume_window.gcode'

# tags of commands written to the machine, oldest first ; popped on each 'ok'
SENT_FIFO = deque()
# heating commands that block the machine until the temperature is reached ; their 'ok'
# means heating is over, whether or not temperature reports come (M155 auto-report)
HEAT_WAIT_CODES = (b'M109', b'M190', b'M191')
HEAT_WAIT_TAGS = set()
W_FIELD = re.compile(r'\bW:(\S+)')
# (tag, command) of the last RESUME_WINDOW commands sent through the buffer accounting
SENT_WINDOW = deque(maxlen=RESUME_WINDOW)
# connected TCP clients (id -> Client)
CLIENTS = {}
CLIENT_COUNTER = 0
STREAM = {'client': None, 'received': 0, 'drained_notice': True}
FILE_ACTIVE = False		# True while a file given on the command line is being piped


class Client:
	"""
		a connected TCP client ; replies go through a bounded outbox so a slow
		client never stalls serial reads: when the outbox is full replies are
		dropped (and counted) instead
	"""
	def __init__(self, writer, channel):
		global CLIENT_COUNTER
		CLIENT_COUNTER += 1
		self.id = CLIENT_COUNTER
		self.writer = writer
		self.channel = channel
		self.sent = 0	# G-code lines forwarded to the machine for this client (control channel)
		self.dropped = 0
		self.outbox = asyncio.Queue(maxsize=OUTBOX_LEN)
		try:
			writer.get_extra_info('socket').setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
		except (AttributeError, OSError):
			pass
		CLIENTS[self.id] = self
		self.task = asyncio.create_task(self._pump())

	def push(self, line):
		try:
			self.outbox.put_nowait(line)
		except asyncio.QueueFull:
			self.dropped += 1

	async def _pump(self):
		try:
			while True:
				line = await self.outbox.get()
				if self.dropped:
					self.writer.write(f"#gp dropped {self.dropped} replies (client too slow)\n".encode())
					self.dropped = 0
				self.writer.write(line.encode('utf8', 'replace') + b'\n')
				await self.writer.drain()
		except (ConnectionError, OSError):
			pass

	async def close(self):
		CLIENTS.pop(self.id, None)
		self.task.cancel()
		try:
			self.writer.close()
			await asyncio.wait_for(self.writer.wait_closed(), 1)
		except (ConnectionError, OSError, asyncio.TimeoutError):
			pass


def broadcast(line):
	""" send a line to every TCP client (never blocks) """
	for client in list(CLIENTS.values()):
		client.push(line)


async def flush_clients(timeout = 1):
	""" best effort to get queued replies out, eg. before exiting """
	async def _flush(client):
		while not client.outbox.empty():
			client.writer.write(client.outbox.get_nowait().encode('utf8', 'replace') + b'\n')
		await client.writer.drain()
	try:
		await asyncio.wait_for(asyncio.gather(*[_flush(c) for c in CLIENTS.values()], return_exceptions=True), timeout)
	except asyncio.TimeoutError:
		pass


async def report_crash(reason):
	"""
		tell clients what was sent last and dump the last sent lines to
		RESUME_WINDOW_FILE, so a print can be resumed even when the G-code
		comes from a network client and there is no file on this machine
	"""
	summary = f"L={LAST_GCODE_LINE} S={STREAM['received']} P={BUFFER_DEBUG['P']} Pstarve={BUFFER_DEBUG['Pstarve']} B={BUFFER_DEBUG['B']}"
	last_tag = SENT_WINDOW[-1][0] if SENT_WINDOW else '-'
	print(f"{reason}: {summary} last={last_tag}")
	try:
		with open(RESUME_WINDOW_FILE, 'w') as f:
			f.write(f"; gp crash ({reason}): {summary}\n")
			f.write(f"; last {len(SENT_WINDOW)} commands sent through buffer accounting, oldest first ;\n")
			f.write(f"; the last ~{BUFFER_DEBUG['Pstarve'] or '?'} moves (planner) + {BUFFSIZE_INIT or '?'} commands may not have been executed\n")
			for tag, cmd in SENT_WINDOW:
				f.write(f"{cmd.decode(errors='replace').rstrip()} ; @{tag}\n")
		print(f"last sent commands written to {RESUME_WINDOW_FILE}")
	except OSError as e:
		logger.error(f"could not write {RESUME_WINDOW_FILE}: {e}")
	broadcast(f"#gp crash {reason} {summary} last=@{last_tag} window={len(SENT_WINDOW)}")
	await flush_clients()

async def echo_ping(tcp_queue, file_queue):
	while True:
		if PING_ENABLED:
			print(f"ping {BUFFSIZE=} {len(tcp_queue)=}, {len(file_queue)=} {MACHINE_IS_HEATING=} {INHIBIT_FILE_SEND=}")
		await asyncio.sleep(5)

def wake_writer():
	""" call after INHIBIT_FILE_SEND or MACHINE_IS_HEATING become False """
	WRITER_WAKEUP.set()


async def wait_for_slot(timeout = BUFFER_FULL_WAIT):
	""" returns as soon as an 'ok' frees a slot, or after `timeout` (BUFFSIZE resets) """
	try:
		await asyncio.wait_for(SLOT_FREED.wait(), timeout)
	except asyncio.TimeoutError:
		pass

def get_last_known_Z(cmd):
	import re
	pattern = re.compile(b'\\bG([01235])(?!\\d)[^;]*?\\bZ(-?\\d*\\.?\\d+)',)
	m = pattern.search(line)
	if m:
		LAST_KNOWN_Z = m.group(2)
		print("Z value:", m.group(2))


def set_hot(why):
	global MACHINE_IS_HEATING
	if MACHINE_IS_HEATING:
		result.info(f"Machine is hot! ({why})")
	MACHINE_IS_HEATING = False
	wake_writer()


def write_to_machine(ser, item, accounted):
	"""
		item is (tag, bytes) ; `accounted` lines already took a buffer slot
		(BUFFSIZE was decremented in send_gcode_line()), control channel lines
		take theirs now: their 'ok' increments BUFFSIZE like any other
	"""
	global BUFFSIZE
	tag, data = item
	ser.write(data)
	SENT_FIFO.append(tag)
	if data[:4].upper() in HEAT_WAIT_CODES and data[4:5] in (b' ', b'\n', b''):
		# its 'ok' comes when the machine is done heating: that is what ends MACHINE_IS_HEATING
		HEAT_WAIT_TAGS.add(tag)
	if accounted:
		SENT_WINDOW.append(item)
	elif tag != '-' and type(BUFFSIZE) is int:
		BUFFSIZE -= 1


async def serial_write(ser, tcp_queue, file_queue):
	"""
		event-driven: sleeps on WRITER_WAKEUP until there is something to send.
		WRITER_WAKEUP is set when an item is added to tcp_queue or file_queue
		(AsyncDeque(wakeup=...)) and by wake_writer() when INHIBIT_FILE_SEND or
		MACHINE_IS_HEATING change. Control channel (tcp) items always go first.
	"""
	logger.info("serial_write()")
	try:
		while True:
			# clear *before* looking at the queues: an item added after the checks
			# sets the event again, so wait() can't miss it
			WRITER_WAKEUP.clear()
			if len(tcp_queue):
				write_to_machine(ser, await tcp_queue.take(), accounted=False)
			elif len(file_queue) and not (INHIBIT_FILE_SEND or MACHINE_IS_HEATING):
				write_to_machine(ser, await file_queue.take(), accounted=True)
			else:
				await WRITER_WAKEUP.wait()
				continue
			# let serial_read() and the TCP handlers run between two lines
			await asyncio.sleep(0)
	except RuntimeError:
		print("serial_write(): lost connection")
	except serial.serialutil.SerialException as e:
		logger.fatal(f"SerialException: CPU reboot? ({e})")
		await report_crash("serial write failed")
		# TODO cleanup, cancel tasks, reconnect, etc.
	except Exception as e:
		logging.exception("Unexpected error in serial_task")
		raise
	finally:
		print(f"{LAST_KNOWN_Z=} {START_AT_LINE=} P={BUFFER_DEBUG['P']} LP: L={LAST_GCODE_LINE};P={BUFFER_DEBUG['P']}")
	logger.info("serial_write() was quit")


async def serial_read(ser, tcp_queue):
	global BUFFSIZE, BUFFSIZE_INIT, MACHINE_IS_HEATING, INHIBIT_FILE_SEND

	logger.info("serial_read()")

	# ser.readline() blocks (up to the serial timeout) ; called from the event loop it
	# froze everything else, TCP clients included, until the machine said something.
	# A daemon thread does the blocking reads and hands the lines over.
	loop = asyncio.get_running_loop()
	serial_lines = asyncio.Queue()
	def _blocking_reader():
		while True:
			try:
				raw = ser.readline()
			except Exception as e:
				loop.call_soon_threadsafe(serial_lines.put_nowait, e)
				return
			loop.call_soon_threadsafe(serial_lines.put_nowait, raw)
	threading.Thread(target=_blocking_reader, name='serial_read', daemon=True).start()

	while True:
		raw = await serial_lines.get()
		if isinstance(raw, serial.serialutil.SerialException):
			logger.fatal("SerialException: CPU reboot?")
			print(f"{LAST_KNOWN_Z=} {START_AT_LINE=}")
			await report_crash("serial read failed")
			exit(1)
		elif isinstance(raw, Exception):
			raise raw
		reply = raw.decode(errors='replace').strip()
		# relay everything the machine says to TCP clients ; 'ok' lines are tagged
		# with the command they acknowledge (the machine acks in the order it received)
		if reply:
			if reply.startswith('ok'):
				ok_tag = SENT_FIFO.popleft() if SENT_FIFO else '-'
				broadcast(f"<{reply} @{ok_tag}")
				if ok_tag in HEAT_WAIT_TAGS:
					HEAT_WAIT_TAGS.discard(ok_tag)
					if not HEAT_WAIT_TAGS:
						set_hot(f"ok for @{ok_tag}")
			else:
				broadcast(f"<{reply}")
		if reply.startswith('ok'):
			try:
				reply = reply.split(' ')[1:]
				try:
					BUFFER_DEBUG['P'] = int(reply[0].lstrip('P'))   # retrieving current machine buffer status
					if BUFFER_DEBUG['P'] > BUFFER_DEBUG['Pstarve']:
						# setting the starvation limit for planner buffer ; should only happen once
						BUFFER_DEBUG['Pstarve'] = BUFFER_DEBUG['P']
						logger.info(f"planner buffer starvation threshold set to {BUFFER_DEBUG['P']}")
					elif BUFFER_DEBUG['P'] == BUFFER_DEBUG['Pstarve']:
						if PRINT_STARTED:
							logger.info(f"planner buffer is starving (host too slow?)")
				except ValueError:
					logger.error(f"ValueError: could not extract 'P' from {reply}")
				except IndexError:
					logger.error(f"IndexErrorXHFJ4JS7 : could not extract 'P' from {reply}")

				try:
					BUFFER_DEBUG['B'] = int(reply[1].lstrip('B'))
					if BUFFSIZE is None:
						BUFFSIZE = BUFFER_DEBUG['B']
						# TODO confirm readiness by playing a tune and/or blinking LEDs, useful to identify printer when there many -> in printer config
					#elif BUFFSIZE is False and WAIT_AND_QUIT:
					#	BUFFSIZE = True
						BUFFSIZE_INIT = BUFFER_DEBUG['B']	# NOTE: workaround to missed BUFFSIZE increments
						logger.info(f"set {BUFFSIZE_INIT=}")

					# NOTE: this happens quite a lot.. but why?
					# TODO: print error count/ratio?
					#elif BUFFSIZE != BUFFER_DEBUG['B']:
					#	logger.warning(f"buffer discrepancy: {BUFFER_DEBUG['B']=}, {BUFFSIZE=}, ({BUFFER_DEBUG=})")
				except ValueError:
					logger.error(f"ValueError: could not extract 'B' from {reply}")
				except IndexError:
					try:
						BUFFER_DEBUG['B'] = int(reply[0].lstrip('B'))
						logger.info(f"extracted 'B' from {reply} (with errors)")
					except:
						logger.error(f"IndexError: could not extract 'B' from {reply}")
					finally:
						logger.info(f"serial (or Marlin?) bug: reply={'ok '+' '.join(reply)}")


			#if WAIT_AND_QUIT:
			#	print(f"{BUFFSIZE} {BUFFER_DEBUG['B']}")
			#	# this is pretty flaky...
			#	if BUFFSIZE == BUFFER_DEBUG['B']:
			#		result.critical(f"quitting soon {reply}")
			#		BUFFSIZE = True
			except Exception as e:
				logger.error(f"ERROR: XHFJ5JS8 {e}: {reply}")
			#else:
			finally:	# NOTE: `finally:` instead of `else:` may fix the missing BUFFSIZE increments!
				# NOTE: BUFFSIZE may be negative: control channel commands are sent even when
				# the buffer is full (their 'ok' gives the slot back like any other)
				if type(BUFFSIZE) is int:
					#result.debug(reply)
					BUFFSIZE += 1
					SLOT_FREED.set()
				else:
					result.warning(f"received '{reply}' but machine was not ready and no command was sent by this instance")
					continue
		elif reply.startswith('echo:busy: processing'):
			WAITING_FOR_SO_LONG=0
			result.debug(reply)
		elif reply.startswith('X:'):
			# position report: says nothing about heating
			print(reply, BUFFSIZE)
		elif reply.startswith('T:'):
			# temperature report ; while M109/M190 waits, Marlin appends W:<seconds left> (or W:?)
			# NOTE: W is the *last* field, so the old `"W:0 " in reply` test never matched, and
			# heating only ended with a later report without W: none comes without M155 auto-report
			print(reply, BUFFSIZE)
			wait = W_FIELD.search(reply)
			if wait is None:
				# not waiting ; ignored while a heating command waits for its 'ok' (that 'ok' decides)
				if not HEAT_WAIT_TAGS:
					set_hot("temperature report without W:")
			elif wait.group(1) == '0':
				set_hot("W:0")
			elif not MACHINE_IS_HEATING:
				MACHINE_IS_HEATING = True
				result.info("Machine is heating...")

			# TODO use W value from T:189.79 /198.00 B:31.18 /70.00 @:127 B@:127 W:? and adapt "WAITING_FOR_SO_LONG"

		elif reply == 'echo:busy: paused for user':
			INHIBIT_FILE_SEND = True	# NOTE this si bad! it seems it *sometimes* prevents unpausing!
		elif reply.startswith( ('echo', '//') ):
			if reply.startswith('echo:Unknown command:'):
				result.error(reply)
			else:
				result.info(reply)
		elif BUFFSIZE is None and (reply in ('start', 'pages_ready', 'wait') or reply.startswith( ( 'T:', ) )):
			result.info(f"machine ready ({reply})")
			if not ADVANCED_OK_WORKAROUND:
				#ser.write(b'G4\n')
				await tcp_queue.put(('-', b'G4\n'))
				result.debug('G4; dwell for no time just so we get a clue of the queue size')
			else:
				BUFFSIZE = ADVANCED_OK_WORKAROUND
		elif reply == 'wait':
			# NOTE: 'wait' means buffer is empty!!
			# NOTE: we shouldn't actually *need* the 'wait' messages (like in GWiz) except for the missed BUFFSIZE increments from time to time!!

			# NOTE: this condition seems wrong..
			#if BUFFER_DEBUG['P'] > 0 and BUFFSIZE>BUFFSIZE_INIT:
				#print(f"was waiting in vain, updated buffer info! ({BUFFER_DEBUG['P']} -> {BUFFER_DEBUG['Pstarve']}, resetting {BUFFSIZE=} to {BUFFER_DEBUG['B']=}")
				#logger.info(f"was waiting in vain, updated buffer info! ({BUFFER_DEBUG['P']} -> {BUFFER_DEBUG['Pstarve']}, resetting {BUFFSIZE=} to {BUFFSIZE_INIT=} ({BUFFER_DEBUG['B']=})")
				# TODO try removing this (?) and see if prints fail!
				#BUFFER_DEBUG['P'] = BUFFER_DEBUG['Pstarve']
			if type(BUFFSIZE) is int and BUFFSIZE <= 0:
				logger.info(f"was waiting in vain, resetting BUFFSIZE ({BUFFER_DEBUG=})")
				# TODO try removing this and see if prints fail! NOTE: if BUFFSIZE is dropped, we may still need BUFFSIZE_INIT here (in case of errors extracting 'B')
				BUFFSIZE = BUFFER_DEBUG['B']
				SLOT_FREED.set()
				# the machine's queue is empty, so the 'ok's still expected were lost
				if SENT_FIFO:
					broadcast(f"#gp resync: {len(SENT_FIFO)} acks lost ({' '.join('@'+t for t in SENT_FIFO)})")
					SENT_FIFO.clear()
				if HEAT_WAIT_TAGS:
					# heating commands included: they are done too
					HEAT_WAIT_TAGS.clear()
					set_hot("machine idle ('wait')")
			result.debug(reply)
		elif reply.startswith('Error:'):
			logger.error(reply)
		#elif ...   # TODO fatal messages (machine halts)
		#	result.fatal(reply)
		#	logger.fatal(reply)
		#	exit()
		else:
			result.warning(reply)

		await asyncio.sleep(0)	# let the other tasks run if lines are piling up

async def send_gcode_line(line, file_queue, tag):
	"""
		wait for a free slot in the machine's buffer, then queue `line` (str) for
		serial_write() ; comments and blank lines are dropped

		used for file lines (tag F<n>) and stream lines (tag S<n>)
	"""
	global BUFFSIZE, BUFFSIZE_INIT, WAITING_FOR_SO_LONG, PRINT_STARTED

	while INHIBIT_FILE_SEND or MACHINE_IS_HEATING:
		await asyncio.sleep(.1)

	if line.startswith(';'):
		result.debug(line.strip())
		return
	cmd = line.split(';',1)[0].strip()
	if not len(cmd):
		return
	while True:
		SLOT_FREED.clear()	# before looking at BUFFSIZE, so a freed slot can't be missed
		try:
			# note.. we *may* be losing instructions there when we get a TypeError! because we loop over and read a new line? (maybe)
			if BUFFSIZE > 0:
				BUFFSIZE -= 1
				logger.debug(f"P:{BUFFER_DEBUG['P']}\tB:{BUFFER_DEBUG['B']}\tB':{BUFFSIZE}\t>>>{cmd}<<<")
				if cmd == 'M75':
					PRINT_STARTED = True
				elif cmd == 'M76':
					PRINT_STARTED = False
				elif cmd == 'M77':
					PRINT_STARTED = None
				print(f"P:{BUFFER_DEBUG['P']}\tB:{BUFFER_DEBUG['B']}\tB':{BUFFSIZE}\t{cmd}")
				#ser.write(bytes(cmd,args.encoding)+b'\n')
				await file_queue.put((tag, bytes(cmd,args.encoding)+b'\n'))
				WAITING_FOR_SO_LONG = 0
				break
			elif BUFFER_DEBUG['B'] == 0:
				await wait_for_slot()
			else:
				WAITING_FOR_SO_LONG-=1
				if WAITING_FOR_SO_LONG >= 1000:
					logger.warning(f"resetting {BUFFSIZE=} to {BUFFER_DEBUG['B']=}")
					BUFFSIZE = BUFFER_DEBUG['B']
					WAITING_FOR_SO_LONG = 0
				try:
					await wait_for_slot()
				except KeyboardInterrupt:
					await asyncio.sleep(1)
					logger.error("BUFFSIZE (1): user manual reset (KeyboardInterrupt)")
					BUFFSIZE = BUFFSIZE_INIT
		except TypeError:
			# jeu 17 jui 2025 14:44:50 CEST
			# crashed here in the middle of a print.. added the KeyboardInterrupt thing but
			# the printer needed a reboot (and re-home with manual offsets (6mm on X!) so I
			# don't think the issue is with `gp`
			try:
				await wait_for_slot()
			except KeyboardInterrupt:
				await asyncio.sleep(1)
				logger.error("BUFFSIZE (1): user manual reset (KeyboardInterrupt)")
				BUFFSIZE = BUFFSIZE_INIT
		finally:
			await asyncio.sleep(0)	# file_queue.put() already waits while the queue is full


async def file_reader(gcodes, file_queue):
	global LAST_GCODE_LINE, FILE_ACTIVE

	if START_AT_LINE:
		if len(gcodes) > 1:
			raise NotImplementedError("support for multiple gcode files is required")
		class BackTracker(deque):
			def shove(self, item):
				if self.full: self.get()
				self.put(item)

		backtrack_list = BackTracker(**BACKTRACKING_PARAMS)

	if not gcodes:
		return
	FILE_ACTIVE = True	# keeps stream lines from being interleaved with file lines
	try:
		for input_file in gcodes:
			while INHIBIT_FILE_SEND or MACHINE_IS_HEATING:
				await asyncio.sleep(1)
			logger.info(f"piping gcode from {input_file}")
			with (open(input_file) if isinstance(input_file, str) else input_file) as gcode:
				LAST_GCODE_LINE = -1
				for line in gcode:
					LAST_GCODE_LINE += 1
					# mechanism to allow resuming a print after a firmware crash
					if START_AT_LINE is not None:
						if START_AT_LINE > LAST_GCODE_LINE:
							backtrack_list.shove(line)
							get_last_known_Z(line)
							continue
						elif START_AT_LINE == LAST_GCODE_LINE:
							await file_queue.put(('R', bytes(f'G92 Z{LAST_KNOWN_Z}\n','ascii')))
							await file_queue.put(('R', bytes(f'G0 Z{LAST_KNOWN_Z+5}\n','ascii')))
							await file_queue.put(('R', b'G28 XY\n'))
							while not backtrack_list.empty():
								await file_queue.put(('R', backtrack_list.get()))
							del backtrack_list

					await send_gcode_line(line, file_queue, f'F{LAST_GCODE_LINE}')
			await asyncio.sleep(.1)
	finally:
		FILE_ACTIVE = False


async def stream_reader(stream_lines, file_queue):
	""" feeds lines received on the stream port to the machine, same accounting as files """
	async for n, data in stream_lines:
		while FILE_ACTIVE:
			await asyncio.sleep(.1)
		await send_gcode_line(data.decode(args.encoding, errors='replace'), file_queue, f'S{n}')
		if not len(stream_lines) and STREAM['client'] is None and not STREAM['drained_notice']:
			STREAM['drained_notice'] = True
			msg = f"stream drained after line {n} ; waiting for a stream client to reconnect"
			logger.warning(msg)
			print(msg)
			broadcast(f"#gp {msg}")


import termcolor
async def handle_stream(reader, writer, stream_lines):
	"""
		stream port: G-code lines are queued (up to READAHEAD lines) and sent with
		buffer accounting ; reading the socket stops while the queue is full so the
		client gets TCP backpressure. If the client goes away, queued lines are still
		sent and a new client can continue (the greeting says how many lines were
		received so far: resend from the next one)
	"""
	device_ip = writer.get_extra_info("peername")[0]
	if STREAM['client'] is not None:
		logger.warning(f"refused stream client from {device_ip}: client {STREAM['client'].id} is streaming")
		try:
			writer.write(f"#gp busy: client {STREAM['client'].id} is already streaming\n".encode())
			await writer.drain()
			writer.close()
		except (ConnectionError, OSError):
			pass
		return

	client = Client(writer, 'stream')
	STREAM['client'] = client
	logger.info(termcolor.colored(f"new stream client {client.id} from {device_ip}",'green'))
	client.push(f"#gp hello client={client.id} channel=stream lines_received={STREAM['received']} queued={len(stream_lines)}")
	try:
		while True:
			data = await reader.readline()
			if not data:
				break
			if not data.endswith(b'\n'):
				# connection lost in the middle of a line: "G1 X10" could have been "G1 X100"
				logger.warning(f"discarding incomplete last line from stream client {client.id}: {data!r}")
				break
			STREAM['received'] += 1
			await stream_lines.put((STREAM['received'], data))	# blocks while the read-ahead is full
	except (ConnectionError, OSError, ValueError) as e:	# ValueError: line longer than the reader's limit
		logger.warning(f"stream client {client.id}: {e}")
	finally:
		STREAM['client'] = None
		STREAM['drained_notice'] = False
		await client.close()
		msg = f"stream client {client.id} disconnected after line {STREAM['received']} ({len(stream_lines)} lines still queued)"
		logger.info(msg)
		print(msg)
		broadcast(f"#gp {msg}")


async def handle_tcp_requests(reader, writer, tcp_queue, file_queue = (), stream_lines = ()):
	global INHIBIT_FILE_SEND, BUFFSIZE, MACHINE_IS_HEATING, PING_ENABLED, START_AT_LINE, BACKTRACKING_PARAMS

	device_ip = writer.get_extra_info("peername")[0]
	client = Client(writer, 'control')
	logger.info(termcolor.colored(f"new client {client.id} connection from {device_ip}",'green'))
	client.push(f"#gp hello client={client.id} channel=control")

	try:
		while True:
			data = await reader.readline()
			if not data:
				break	# EOF: client is gone
			try:
				if data.strip() == b'':
					pass
				elif data == b'go\n':
					INHIBIT_FILE_SEND = False
					wake_writer()
					print("floodgates are open!")
					client.push("#gp go")
				elif data == b'pause\n':
					INHIBIT_FILE_SEND = True
					print("pausing print")
					client.push("#gp pause")
				elif data == b'hot\n':
					MACHINE_IS_HEATING = False
					wake_writer()
					print(f"machine state set to hot")
				elif data == b'info\n':
					info = f"{BUFFSIZE=} {len(tcp_queue)=} {len(file_queue)=} {len(stream_lines)=} {MACHINE_IS_HEATING=} {INHIBIT_FILE_SEND=} stream_received={STREAM['received']} clients={len(CLIENTS)}"
					print(f"info: {info}")
					client.push(f"#gp info {info}")
				elif data == b'ping\n':
					PING_ENABLED = not PING_ENABLED
					print(f"ping {'enabled' if PING_ENABLED else 'disabled'}")
				#elif data.startswith(b"start@"):
				#	START_AT_LINE = int(data.split(b'@')[1].strip())
				elif data.startswith(b'buffsize='):
					BUFFSIZE = int(data.split(b'=')[1].strip())
					SLOT_FREED.set()
					print(data)
				elif data.startswith(b"resume_on_crash:"):
					# NOTE: not functional yet, see file_reader()
					param = data.split(b":")[1].strip().split(b':')
					dic = {}
					for p in param:
						p = p.split(b'=')
						dic[p[0]] = p[1]
					BACKTRACKING_PARAMS, START_AT_LINE = {'maxlen': BUFFER_DEBUG['P']-int(dic['P']),}, dic['L']

				else:
					#logger.info(termcolor.colored(f"TCP FORWARD: {data}",'yellow'))
					if data == b'M108\n':
						INHIBIT_FILE_SEND = False
						wake_writer()
						print("INHIBIT_FILE_SEND disabled :-)")
					# comments don't get an 'ok' from the machine, so they are not sent
					cmd = data.split(b';',1)[0].strip()
					if cmd:
						client.sent += 1
						await tcp_queue.put((f"I{client.id}.{client.sent}", cmd+b'\n'))
			except Exception as e:
				print(e)
			finally:
				await asyncio.sleep(0)
	except (ConnectionError, OSError) as e:
		logger.info(f"client {client.id}: {e}")
	finally:
		await client.close()
	logger.info(f"client {client.id} ({device_ip}) disconnected")


async def main( ser, args, gcodes ):
	#global BUFFSIZE, BUFFSIZE_INIT#, WAIT_AND_QUIT

	def _open( file ):
		try:
			return open(input_file, 'r')
		except TypeError:
			return file

	from async_deque import AsyncDeque
	# NOTE: un peu limite nul/overkill d'utiliser une deque si on en a 2!
	async with AsyncDeque(maxlen=MAX_QUEUE_LEN, wakeup=WRITER_WAKEUP) as tcp_queue, \
			AsyncDeque(maxlen=MAX_QUEUE_LEN, wakeup=WRITER_WAKEUP) as file_queue, \
			AsyncDeque(maxlen=args.readahead) as stream_lines:
		server = await asyncio.start_server(
			lambda r, w: handle_tcp_requests(r,w,tcp_queue,file_queue,stream_lines),
			'0.0.0.0', args.tcp_port)
		stream_server = await asyncio.start_server(
			lambda r, w: handle_stream(r,w,stream_lines),
			'0.0.0.0', args.stream_port)
		logger.info(f"listening on TCP ports {args.tcp_port} (control) and {args.stream_port} (stream, read-ahead {args.readahead} lines)")

		def handle_task_exception(loop, context):
			msg = context.get("exception", context["message"])
			logging.error(f"Unhandled exception in task: {msg}", exc_info=context.get("exception"))

		loop = asyncio.get_event_loop()
		loop.set_exception_handler(handle_task_exception)

		asyncio.get_event_loop().set_debug(True)
		await asyncio.gather(
			echo_ping(tcp_queue, file_queue),
			server.serve_forever(),
			stream_server.serve_forever(),
			serial_read(ser, tcp_queue),
			serial_write(ser, tcp_queue, file_queue),
			file_reader(gcodes, file_queue),
			stream_reader(stream_lines, file_queue),
		)

	#WAIT_AND_QUIT = True
	#
	#logger.debug(f"no gcode left, waiting for machine to finish")
	#while type(BUFFSIZE) is int and BUFFSIZE is not True:
	#	await asyncio.sleep(BUFFER_FULL_WAIT)
		#print(f"P:{BUFFER_DEBUG['P']}\tB:{BUFFER_DEBUG['B']}\t{BUFFSIZE}")
		#await asyncio.sleep(1)
	logger.info("stopping TCP server")
	server.stop()

	logger.info(f"all done ; ex(c)iting!")
	print(f"all done ; ex(c)iting!")
	exit()



if __name__ == '__main__':
	import argparse

	parser = argparse.ArgumentParser(
		prog="gp",
		description="gpipe is a very simple program that reads gcode from a\nfile (or standard input if no filenames are provided) and pipes it to a machine \non a serial port.",
	)
	parser.add_argument("-c", "--config", help="machine configuration", default = None, metavar="file")
	parser.add_argument("-p", "--port", default = None, help="serial port override", metavar="device")
	parser.add_argument("-b", "--baudrate", default = None, type=int, help="baudrate override", metavar="int")
	parser.add_argument("-t", "--timeout", default = SERIAL_TIMEOUT, type=int, help="serial timeout ({SERIAL_TIMEOUT} [s])", metavar="int")
	parser.add_argument("-e", "--encoding", default = 'utf8', type=str, help="encoding to use when sending to the machine (utf8)", metavar="str")

	parser.add_argument("-g", "--gcode", help="gcode to preload (can be specified multiple times)", default = None, metavar="file", nargs='*')
	parser.add_argument("--tcp-port", default = TCP_PORT, type=int, help=f"control port ({TCP_PORT})", metavar="int")
	parser.add_argument("--stream-port", default = STREAM_PORT, type=int, help=f"G-code stream port ({STREAM_PORT})", metavar="int")
	parser.add_argument("--readahead", default = READAHEAD, type=int, help=f"stream lines buffered before TCP backpressure kicks in ({READAHEAD})", metavar="int")
	parser.add_argument("--go", action="store_true", help="start sending file/stream lines right away (default: wait for `go` on the control port)")

	# TODO doesn't seem to work with config file
	#parser.add_argument("-l", "--log", default = '/var/log/GWiz/gp.log', help="write log to file", metavar="file")
	parser.add_argument("--log-level", default = None, help="log level", metavar="str")
	parser.add_argument("--log-mode", default = 'a', help="open log in mode [w|a]", metavar="str")

	parser.add_argument("-o", "--out", default = None, help="write machine I/O to file", metavar="file")
	parser.add_argument("--out-level", default = 'INFO', help="machine output level", metavar="str")
	parser.add_argument("--out-mode", default = 'w', help="open machine output file in mode [w|a]", metavar="str")
	args = parser.parse_args()


	if args.log_level:
		logger.setLevel(args.log_level)
	logger.debug(f"Logging initialized: {__name__}")

	ser = serial.Serial(timeout=args.timeout)

	out_formatter = logging.Formatter('%(levelname)s:%(message)s')
	if args.config is not None:
		#out_formatter = logging.Formatter('%(levelname)s\t%(message)s')	# keep for debugging..
		"""
			read machine config
		"""
		with open(args.config) as machineconf:
			while True:
				line = machineconf.readline().split('=')
				match line[0]:
					case 'machine_name':
						machine_name = line[1].rstrip('\n')
					case 'serial_port':
						ser.port = line[1].rstrip('\n') if args.port is None else args.port
						logger.debug(f"serial port: {ser.port}")
					case 'baudrate':
						ser.baudrate = int(line[1].rstrip('\n')) if args.baudrate is None else args.baudrate
						logger.debug(f"serial baudrate: {ser.baudrate}")
					case 'maxtemp':
						#maxtemp = [int(i) for i in line[1].rstrip('\n').split(',')]
						pass
					case '# G-Code starts here\n':
						break
					case other:
						if not line[0].startswith('#') and line[0] != '\n':
							logger.error(f"unrecognized config option: {line}")
	else:
		machine_name = "machine"
		if args.port is None:
			# TODO auto-detection 
			raise NotImplementedError("No serial sport specified")
		else:
			ser.port = args.port
		ser.baudrate = args.baudrate

	result = logging.getLogger(machine_name)
	f_handler = logging.FileHandler( machine_name+'.out' if args.out is None else args.out )	# TODO allow writing to stdout
	f_handler.setFormatter( out_formatter )
	result.addHandler(f_handler)
	result.setLevel(args.out_level)

	import pendulum
	TIME_FMT = "%Y-%m-%d %H:%M:%S"
	#TIME_FMT = "%H:%M:%S.%s"
	TIME_LEN = len(pendulum.now().strftime(TIME_FMT))+1
	result.info(f";{pendulum.now()}:Logging initialized for {machine_name}")


	# Validate GCODE input
	if args.gcode:
		import os
		for gcode in args.gcode:
			if gcode is not None and os.path.exists(gcode):
				if os.path.isfile(gcode):
					if gcode.strip().lower().endswith( (".gcode", ".g") ):
						continue
					else:
						logger.critical(f"{gcode} does not have .gcode or .g extension.")
						exit()
				else:
					logger.critical(f"{gcode} is not a file.")
					exit()
			elif gcode is not None:
				logger.critical(f"{gcode} does not exist.")
				exit()
			logger.debug(f"adding gcode file: {gcode}")
		gcodes = args.gcode
	else:
		from sys import stdin
		if stdin.isatty():
			logger.debug("no gcode file: serving TCP clients only")
			gcodes = []
		else:
			logger.debug("reading gcode from stdin")
			gcodes = [ stdin ]

	if args.go:
		INHIBIT_FILE_SEND = False



	try:
		ser.open()
	except serial.serialutil.SerialException:
		logger.fatal(f"could not open {ser.port}")
	else:
		try:
			asyncio.run(main( ser, args, gcodes ))
		except RuntimeError:
			pass
		#except KeyboardInterrupt:
		#	logger.fatal(f"aborted by user (ctrl+c)")

