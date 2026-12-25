# vim: number noet ts=4
"""
	Marlin reply parsing, shared by every machine tracker (serial or through gp)

	see https://reprap.org/wiki/G-code#Replies_from_the_RepRap_machine_to_the_host_computer
"""
import re

_TEMP = re.compile(r'\b([A-Z]\d?):\s*(-?\d+(?:\.\d+)?)\s*/\s*(-?\d+(?:\.\d+)?)')
_POWER = re.compile(r'(?:^|\s)([A-Z]\d?)?@:(\d+)')
_ADVANCED_OK = re.compile(r'^ok\b.*?\bP(\d+)\s+B(\d+)')


def is_temperature_report(reply):
	""" ' T:189.79 /198.00 B:31.18 /70.00 @:127 B@:127' or 'ok T:...' (M105) """
	return reply.startswith('T:') or reply.startswith('ok T:') or reply.startswith(' T:')


def parse_temperatures(reply):
	"""
		returns {label: (temperature, target, power)} ; power is None when not reported
		'T:189.79 /198.00 B:31.18 /70.00 @:127 B@:127 W:?' -> {'T': (189.79, 198.0, 127), 'B': (31.18, 70.0, 127)}
	"""
	powers = {}
	for label, power in _POWER.findall(reply):
		powers[label or 'T'] = int(power)
	return { label: (float(temp), float(target), powers.get(label)) for label, temp, target in _TEMP.findall(reply) }


def parse_advanced_ok(reply):
	""" 'ok P15 B3' -> (15, 3) ; (None, None) without ADVANCED_OK """
	m = _ADVANCED_OK.match(reply)
	return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def parse_unknown_command(reply):
	""" 'echo:Unknown command: "X1"' -> 'X1' ; None for anything else """
	if reply.startswith('echo:Unknown command:'):
		try:
			return reply.split('"', 2)[1]
		except IndexError:
			return reply[len('echo:Unknown command:'):].strip()
	return None


def parse_position(reply):
	""" 'X:0.00 Y:0.00 Z:10.00 E:0.00 Count X:0 Y:0 Z:16000' -> 'X:0.00 Y:0.00 Z:10.00 E:0.00' """
	return reply.split(' Count ', 1)[0]
