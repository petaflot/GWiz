#!/usr/bin/env python3
# vim: number
from __future__ import annotations  # NOTE: what does this actually do?
import os
import sys
import time
import asyncio
import logging
import logging.config
logging.config.fileConfig(fname='logging.ini', disable_existing_loggers=False)
logger = logging.getLogger('stderrLogger')

import urwid
try:
    import bytes_as_braille as bab
except (ImportError, RuntimeError) as e:
    logger.error(f"not using bytes_as_braille ({e})")
    bab = None
from collections import deque, OrderedDict
from itertools import islice
from proghelp import *
from machine.marlin import is_temperature_report, parse_temperatures, parse_unknown_command, parse_position

EXTRA_DEBUG = False

# HARDWARE TESTS REQUIRED: the machine/pile rewrite and `--gp` of 2026-12 were only tested
# against a simulated Marlin ; see "HARDWARE TESTS REQUIRED" in README.md.

"""
TODOs:

# TODO allow inserting command at top of pile or somewhere in the middle

* implement replies to
- !! / Error: / fatal:
- rs / Resend
- busy:<reason>
in general: https://reprap.org/wiki/G-code#Replies_from_the_RepRap_machine_to_the_host_computer
https://reprap.org/wiki/G-code#Action_commands

* force sending M108, M112, M410, M876 even if buffer throttling active (EMERGENCY_PARSER)
* commands added to "User input pile" not on the bottom, but on top!
* allow read commands from pipe (or command ie. python)
* allow '\n' in user input to send more than one command at once
* use ':' to prefix command mode, sort-of like vim
* python-format config?
* automatic machine detection based on report UUID and machine name reported from firmware
* automatically extract and cache G-Code command usage from https://raw.githubusercontent.com/MarlinFirmware/MarlinDocumentation/master/_gcode/ and list of commands when compiling firmware (requires Marlin patch)
* multiple gcode files on cmd line
* parallel G-Code with z-based interpolation, partial cancel
* display commands number (for history) ; don't consider comments and status messages as commands
* better coloring in piles ; color command in progress (the one on "top" of WIP pile)
* mouse control with XY, XZ, YZ plane selection and position reporting (mouse or from serial device)
* full power is 127%... not cool XD ; honor MAX_BED_POWER (must be set in config, if possible automatically when compiling firmware)
* also see inline TODOs
* pause: do more than just stop to send instructions to the machine ; purge the WIP pile so we can continue sending instructions manually
* several machines/peers at once (trackers)

Weird:
- Marlin ommits 'C:' prefix to coordinates?
"""

loop, machine, edit, machine_pos, messages, tbars, info_dic, machine_status, cmd_pile, editmap = [None for _ in range(10)]
ack_pile, wip_pile, wai_pile, gcode_piles = None, None, None, {}
machine_name = 'machine'
result = logging.getLogger(machine_name)
PRINT_PAUSED = True
# max lines to show in piles
DISP_ACK_LEN = 30
DISP_WAI_LEN = 10
DISP_WIP_LEN = 8
ACK_HISTORY = 10000     # acknowledged lines kept in memory (the .out file has them all)
MAX_MESSAGES = 20
REDRAW_INTERVAL = .1    # seconds ; the screen is redrawn at most this often, not once per line
UI_CHANGED = [False]    # something outside the piles changed (temperatures, messages, ...)

# exceptions and error messages:
class FormatError(Exception): pass

TIME_FMT = "%Y-%m-%d %H:%M:%S"
#TIME_FMT = "%H:%M:%S.%s"
TIME_LEN = len(time.strftime(TIME_FMT))+1
_now_cache = [None, '']
def now_str():
    """ timestamp string, formatted at most once per second """
    t = int(time.time())
    if t != _now_cache[0]:
        _now_cache[0], _now_cache[1] = t, time.strftime(TIME_FMT, time.localtime(t))
    return _now_cache[1]

# the list of commands that the machine supports ; populated later
valid_commands = {}


def clip_text(markup):
    # one line per row, so piles keep a fixed height and rendering stays cheap
    return urwid.Text(markup, wrap='clip')

def linecolor(line, color):
    if line.startswith(';'):
        return ('comment', line)
    parts = line.split(';', 1)
    if len(parts) == 2:
        return [(color, parts[0]), ('comment', ';'+parts[1])]
    return (color, line)


class PileView:
    """
        a title and a fixed-height ListBox ; subclasses keep the rows to show in
        `self.rows` and mark the view dirty, the redraw timer calls `sync()`

        rows are built once, when their line enters the pile, never on redraw
    """
    def __init__(self, name, display_size, style = 'qTitle'):
        self.name = name
        self.display_size = display_size
        self.walker = urwid.SimpleFocusListWalker([])
        self.listbox = urwid.ListBox(self.walker)
        self.widget = urwid.Pile([ clip_text((style, name)), urwid.BoxAdapter(self.listbox, display_size) ])
        self.dirty = True

    def visible_rows(self):
        raise NotImplementedError

    def sync(self):
        if not self.dirty:
            return False
        self.walker[:] = list(self.visible_rows())
        self.dirty = False
        return True


class WaitPile(PileView):
    """ lines waiting to be sent ; shows the first `display_size` (the next ones to go) """
    def __init__(self, name, lines = (), display_size = DISP_WAI_LEN, color = 'wait'):
        super().__init__(name, display_size)
        self.color = color
        self.content = deque(lines)
        self.rows = deque()
        self._refill()

    def _row(self, line):
        return clip_text(linecolor(line, self.color))

    def _refill(self):
        while len(self.rows) < min(self.display_size, len(self.content)):
            self.rows.append(self._row(self.content[len(self.rows)]))
        self.dirty = True

    def __len__(self):
        return len(self.content)

    def __str__(self):
        return f"<WaitPile: {self.name} ({len(self.content)} lines)>"

    def popleft(self):
        line = self.content.popleft()
        self.rows.popleft()
        self._refill()
        return line

    def appendleft(self, line):
        self.content.appendleft(line)
        self.rows.appendleft(self._row(line))
        if len(self.rows) > self.display_size:
            self.rows.pop()
        self.dirty = True

    def append(self, line):
        self.content.append(line)
        self._refill()

    def visible_rows(self):
        return self.rows


class WipEntry:
    """ a line sent to the machine (or a comment waiting for the lines before it) """
    __slots__ = ('key', 'line', 'channel', 'row', 'text')

    def __init__(self, key, line, channel):
        self.key = key
        self.line = line
        self.channel = channel  # None for comments
        self.text = clip_text(linecolor(line, 'wip'))
        self.row = urwid.Columns([ (TIME_LEN, clip_text(('timestamp', now_str()))), self.text ])

    @property
    def command(self):
        return self.line.split(';', 1)[0].strip()


class WipPile(PileView):
    """ lines sent to the machine, waiting for their 'ok' ; shows the oldest """
    def __init__(self, name, display_size = DISP_WIP_LEN):
        super().__init__(name, display_size)
        self.entries = OrderedDict()   # key -> WipEntry, in sending order
        self.channels = {}             # channel -> deque of keys in sending order (acks come in that order)
        self._comments = 0

    def __len__(self):
        return len(self.entries)

    def __str__(self):
        return f"<WipPile: {self.name} ({len(self.entries)} lines, in flight: { {c: len(k) for c, k in self.channels.items()} })>"

    def inflight(self, channel):
        return len(self.channels.get(channel, ()))

    def add(self, key, line, channel):
        self.entries[key] = WipEntry(key, line, channel)
        self.channels.setdefault(channel, deque()).append(key)
        self.dirty = True

    def add_comment(self, line):
        self._comments += 1
        key = ('comment', self._comments)
        self.entries[key] = WipEntry(key, line, None)
        self.dirty = True

    def take(self, key):
        """
            removes the entry for `key` ; returns it with the entries of the same
            channel sent before it whose 'ok' was lost: ([lost entries], entry)
        """
        entry = self.entries.pop(key, None)
        if entry is None:
            return [], None
        keys = self.channels[entry.channel]
        lost = []
        while keys and keys[0] != key:
            lost_entry = self.entries.pop(keys.popleft(), None)
            if lost_entry is not None:
                lost.append(lost_entry)
        if keys:
            keys.popleft()
        self.dirty = True
        return lost, entry

    def take_leading_comments(self):
        comments = []
        while self.entries:
            key, entry = next(iter(self.entries.items()))
            if entry.channel is not None:
                break
            comments.append(self.entries.pop(key))
            self.dirty = True
        return comments

    def oldest_command(self):
        for entry in self.entries.values():
            if entry.channel is not None:
                return entry
        return None

    def visible_rows(self):
        return [ e.row for e in islice(self.entries.values(), self.display_size) ]


class AckPile(PileView):
    """ processed lines and machine messages ; shows the last `display_size` """
    def __init__(self, name, display_size = DISP_ACK_LEN, initial = ()):
        super().__init__(name, display_size)
        self.rows = deque(maxlen=display_size)
        self.history = deque(maxlen=ACK_HISTORY)
        for markup in initial:
            self.add_message(markup)

    def __len__(self):
        return len(self.history)

    def __str__(self):
        return f"<AckPile: {self.name} ({len(self.history)} lines in history)>"

    def add_entry(self, entry, reply_markup):
        """ reuses the row the line had in the WIP pile, adding the reply and its timestamp """
        entry.text.set_text(linecolor(entry.line, 'acked'))
        entry.row.contents.extend([
            (clip_text(reply_markup), entry.row.options()),
            (clip_text(('timestamp', now_str())), entry.row.options('given', TIME_LEN)),
        ])
        self.rows.append(entry.row)
        self.history.append((entry.line, reply_markup))
        self.dirty = True

    def add_message(self, markup):
        self.rows.append(urwid.Columns([
            (TIME_LEN, clip_text('')),
            clip_text(markup),
            (TIME_LEN, clip_text(('timestamp', now_str()))),
        ]))
        self.history.append((None, markup))
        self.dirty = True

    def visible_rows(self):
        return self.rows

    def sync(self):
        changed = super().sync()
        if changed and len(self.walker):
            self.listbox.set_focus(len(self.walker) - 1)
        return changed


def show_message(markup):
    messages.contents[:0] = [ (urwid.Text(markup), ('pack', None)) ]
    del messages.contents[MAX_MESSAGES:]
    UI_CHANGED[0] = True


"""
    machine events

    each event updates the piles (cheap: a few rows move), then pump() sends what
    can be sent ; the screen is redrawn by redraw_tick(), at most every REDRAW_INTERVAL
"""
cmd_errors = deque()    # commands the machine reported as unknown, waiting for their 'ok'

def acknowledge(key, reply, how = 'ack'):
    lost, entry = wip_pile.take(key)
    for lost_entry in lost:
        ack_pile.add_entry(lost_entry, ('error', '(ok lost)'))
        result.debug(f";!! ERROR ({machine_name}): ok lost:{lost_entry.line}")
    if entry is None:
        if EXTRA_DEBUG: logger.debug(f"ack for a command we don't know: {key} {reply}")
        return
    if how == 'lost':
        ack_pile.add_entry(entry, ('error', '(ok lost)'))
        result.debug(f";!! ERROR ({machine_name}): ok lost:{entry.line}")
    elif how == 'forced':
        ack_pile.add_entry(entry, ('error', '(forced)'))
        result.debug(f";!! ERROR ({machine_name}): forced:{entry.line}")
    elif cmd_errors and entry.command == cmd_errors[0]:
        cmd_errors.popleft()
        ack_pile.add_entry(entry, ('error', 'Unknown command'))
        result.debug(f";!! ERROR ({machine_name}): Unknown command:{entry.line}")
    else:
        ack_pile.add_entry(entry, ('ack_msg', reply))
        result.error(entry.line)    # replayable log of what the machine did
    if reply is not None and is_temperature_report(reply):
        update_temperatures(reply)

def flush_comments():
    for comment in wip_pile.take_leading_comments():
        ack_pile.add_entry(comment, '')
        result.warning(comment.line)

def update_temperatures(reply):
    try:
        for label, (temp, target, power) in parse_temperatures(reply).items():
            bars = tbars.get(label)
            if bars is None:
                continue
            for bar, value in zip(bars, (power, target, temp)):
                if value is not None and bar.current != value:
                    bar.set_completion(value)
                    UI_CHANGED[0] = True
    except (ValueError, IndexError) as e:
        logger.info(f"{e} (GJE72JDH): {bab.to_braille(reply.encode()) if bab else reply}")

def machine_line(reply):
    if reply in ('wait', 'echo:busy: processing'):
        # ignore this shit, we don't need that as a "clock" XD
        # see HOST_KEEPALIVE_FEATURE DEFAULT_KEEPALIVE_INTERVAL BUSY_WHILE_HEATING NO_TIMEOUTS
        return
    if reply.startswith('X:'):
        position = parse_position(reply)
        if machine_pos.text != position:
            machine_pos.set_text(position)
            UI_CHANGED[0] = True
    elif is_temperature_report(reply):
        update_temperatures(reply)
    elif (unknown := parse_unknown_command(reply)) is not None:
        cmd_errors.append(unknown)
        if EXTRA_DEBUG: logger.debug(f"{cmd_errors[-1] = }")
    elif reply.startswith('echo:'):
        ack_pile.add_message(('echo', reply))
        result.info(';; '+reply)
    elif reply.startswith('//'):
        ack_pile.add_message(('misc_status', reply))
        result.info(';; '+reply)
    else:
        # TODO works with Marlin 2.1.x, not 1.x, other firmwres untested (put in config?)
        if reply == 'pages_ready':
            logger.info("machine ready")
            show_message('Machine ready :-)')
        elif reply == 'start':
            machine_status.set_text(('status_OK', machine_status.text))
            UI_CHANGED[0] = True
        ack_pile.add_message(('status_msg', reply))
        # communication from printer ; can't be replayed as-is in gcode so we double-comment it
        result.info(';; '+reply)

def handle_event(event):
    kind = event[0]
    if kind == 'ack':
        acknowledge(event[1], event[2])
    elif kind == 'line':
        machine_line(event[1])
    elif kind == 'lost':
        for key in event[1]:
            acknowledge(key, None, 'lost')
    elif kind == 'status':
        show_message(('', event[1]))
    elif kind == 'ready':
        machine_status.set_text(('status_OK', machine_status.text))
        show_message(('', f"connected to {machine}"))
    elif kind == 'disconnected':
        machine_status.set_text(('status_ERR', machine_status.text))
        show_message(('error', event[1]))
    pump()


"""
    write to machine
"""
def send_line(line, urgent):
    """ returns False when the line could not be sent (it stays where it was) """
    cmd = line.split(';', 1)[0].strip()
    if not cmd:
        if line.strip():
            wip_pile.add_comment(line)  # waits in WIP so the ACK pile keeps the file's order
        return True
    if machine.is_control(cmd):
        machine.control(cmd)
        ack_pile.add_message(('echo', f"{cmd} (sent to gp)"))
        return True
    key = machine.submit(cmd.encode('utf-8'), urgent=urgent)
    if key is None:
        return False
    wip_pile.add(key, line, machine.channel(urgent))
    if EXTRA_DEBUG: logger.debug(f">>> {cmd}")
    return True

def pump():
    """ moves lines from the user pile (always) and the gcode piles (unless paused) to the machine """
    channel = machine.channel(urgent=True)
    while len(wai_pile) and machine.can_send(channel) and wip_pile.inflight(channel) < machine.window_for(channel):
        if not send_line(wai_pile.content[0], urgent=True):
            break
        wai_pile.popleft()

    if not PRINT_PAUSED:
        channel = machine.channel(urgent=False)
        for pile in gcode_piles.values():
            while len(pile) and machine.can_send(channel) and wip_pile.inflight(channel) < machine.window_for(channel):
                if not send_line(pile.content[0], urgent=False):
                    break
                pile.popleft()
    flush_comments()

def set_paused(paused):
    global PRINT_PAUSED
    PRINT_PAUSED = paused
    machine.control('pause' if paused else 'go')
    pump()


"""This is ACK pile', 'all instructions here have been processed"""
commands_ack = [
    ('greeter', " Welcome to G-Code Wizard! "),
    ('', "You may cast your spells now."),
]

"""
    this is WAIT pile, instructions that are scheduled to be sent to the machine
    it is possible to change order and/or insert commands and/or delete commands from this pile

    commands added here will be auto-sent to printer as soon as it is ready

    TODO put this in printer config
"""
commands_wai = [
    'M155 S1',                 # temperatures auto-report
    #'G28',                     # Home all axii
    #'G29 H270',                # get levelling mesh
    #'M420 S1',                # use bed leveling mesh ; needs EEPROM to work properly :-/
    # retract/recover (will be set in firmware)
    # ABS
    #'M207 S1.45 F2500 Z1',    # firmware retraction
    #'M208 S-.5 F6000',

    'M900 T0 L0.02',     # linear advance ; incompatible with step-daemon
    'M900 T0 S0',
    #'M900 T0 S1',

    # motion settings
    #'M201 X5000 Y3500 ; set max accel values',
    #'M203 X200 Y180 Z40 E6; set max feedrates',
]



palette = [
    ('banner', 'black,bold', 'light gray'),
    ('greeter', 'black,bold', 'light gray'),
    ('streak', 'black', 'dark blue'),
    ('acked', 'dark green', ''),
    ('ack_msg', 'black,bold', ''),
    ('status_msg','light green', ''),
    ('wip', 'light green', ''),
    ('wip0', 'white', 'dark blue'),    # topmost line of wip_pile (currently executing)
    ('wait', 'dark cyan', ''),
    ('acked', 'dark green', ''),
    ('echo', 'light magenta', ''),
    ('error', 'light red', 'black'),
    ('comment', 'white', ''),
    ('misc_status', 'dark magenta', ''),
    ('prompt','dark green', 'black'),
    ('input','',''),
    ('timestamp', 'black', ''),
    ('HL0', 'light green', ''),
    ('HL1', 'light cyan', ''),
    ('status_OK', 'black,bold', 'dark green'),
    ('status_UNK', 'black,bold', 'brown'),
    ('status_ERR', 'black,bold', 'dark red'),
    ('div', '', '', '', 'g7', '#d06'),
    # progress bars (text_color, bar_color)
    ('pb_pwr', 'black', 'light gray'),
    ('pb_tgt', 'light magenta', 'dark blue'),
    ('pb_temp', 'black,bold', 'dark red'),

    ('qTitle', 'light gray', 'black'),
]


title = urwid.Text(('banner',' '+PROGNAME+' '), align='center')
titlemap = urwid.AttrMap(title, 'streak')

# one of 'normal', 'search', 'history', 'command'
EDIT_MODE = 'normal'

def commands_by_index(i):
    raise NotImplementedError("history lookback")


class UserInput(urwid.Padding):

    def keypress(self, size, key):
        global EDIT_MODE

        #if key == 'enter':
        #    raise Exception(f"{key = }, {size = }")

        def widget_to_append( text ):
            #raise Exception('widget_to_append', text)
            return urwid.Columns([
                    (6, urwid.Text(text[0])),
                    urwid.Text(text[1]),
                ])

        def append_to_pile( widget ):
            #raise Exception(widget)
            info_dic.contents.append( (widget,('pack', None)) )

        #if key.startswith('ctrl'):
        #    edit.edit_text = key
        # TODO also match on partial strings if there is no ambiguity or obvious precedence
        match key:
            case 'esc':
                EDIT_MODE = 'normal'
                edit.set_caption('>>> ')
                edit.edit_text = ''

            # NOTE both that follow should be a single clause.... too bad we can't just not add "break;" like in C
            case 'meta s':
                EDIT_MODE = 'search'
                edit.set_caption('??? ')
            case '?':
                EDIT_MODE = 'search'
                edit.set_caption('??? ')

            case ':':
                if edit.edit_text == '':
                    EDIT_MODE = 'command'
                    edit.set_caption('### ')
                    return
            case '!':
                if edit.edit_text == '':
                    EDIT_MODE = 'history'
                    edit.set_caption('>>> ')
            case 'ctrl p':
                set_paused(not PRINT_PAUSED)


        if key == 'enter' and edit.edit_text != '':
            match EDIT_MODE:
                case 'normal':
                    try:
                        edit.edit_text = commands_by_index( int(edit.edit_text) )
                        edit.edit_pos = len(edit.edit_text)
                        #messages.contents = [ (urwid.Text(('','entering lookback mode')), ('pack',None)), *messages.contents ]
                        # integer index of a previously typed command ; require confirmation with another 'enter'
                        return
                    except NotImplementedError as e:
                        show_message(('error', f"{e}: not implemented yet"))
                        edit.edit_text = ''
                    except ValueError:
                        # normal command or comment
                        wai_pile.appendleft(edit.edit_text)
                        edit.edit_text = ''
                        info_dic.contents = []
                        pump()
                case 'search':
                    edit.edit_text = ''
                    EDIT_MODE = 'normal'
                    pass
                case 'history':
                    show_message(('error', "history: not implemented yet"))
                    edit.edit_text = ''
                case 'command':
                    match edit.edit_text:
                        case 'run':
                            wai_pile.appendleft('M75 ; Print Job Timer start')  # see also PRINTJOB_TIMER_AUTOSTART
                            set_paused(False)
                        case 'pause':
                            set_paused(True)
                        case 'force':
                            # the oldest command never got its 'ok': consider it done
                            if (entry := wip_pile.oldest_command()) is not None:
                                acknowledge(entry.key, None, 'forced')
                                pump()
                        case 'debug':
                            logger.debug(ack_pile)
                            logger.debug(wip_pile)
                            logger.debug(wai_pile)
                            for pile in gcode_piles.values():
                                logger.debug(pile)
                        case 'quit':
                            logger.info("quit on user request")
                            raise urwid.ExitMainLoop()
                        case _:
                            show_message(('error',f"uh? `{edit.edit_text}`"))
                    edit.edit_text = ''
        else:
            match EDIT_MODE:
                case 'normal':
                    if key == ' ':
                        try:
                            # TODO don't show this, show a more verbose info from online/cached .md
                            info_dic.contents = [ (urwid.Text( valid_commands[edit.edit_text.split(' ')[0]] ), ('pack',None))]
                        except KeyError:
                            info_dic.contents = []
                case 'search':
                    info_dic.contents = []
                    #subcommands = []
                    for command in valid_commands:
                        search_and_highlight( (edit.edit_text+key).split(' '), f"{command}\t{valid_commands[command]}", widget_to_append, append_to_pile )
                    if len(info_dic.contents) == 1:
                        #raise Exception(info_dic.contents[0][0].contents[0][0].get_text())
                        edit.edit_text = info_dic.contents[0][0].contents[0][0].get_text()[0]
                        edit.edit_pos = len(edit.edit_text)
                        EDIT_MODE = 'normal'
                        edit.set_caption('>>> ')
                        return
                        #return super().keypress(119, 'enter')
                case 'command':
                    info_dic.contents = [
                        (urwid.Text('Available commands:'),('pack',None)),
                        (urwid.Text('run (start flushing G-code piles)'),('pack',None)),
                        (urwid.Text('pause'),('pack',None)),
                        (urwid.Text('load <filename.gcode> TODO'),('pack',None)),
                        (urwid.Text('reload <filename.gcode> TODO'),('pack',None)),
                        (urwid.Text('offset X Y <filename.gcode> TODO'),('pack',None)),
                        (urwid.Text('save <filename.gcode> TODO'),('pack',None)),
                        (urwid.Text("flush (abort print & clear 'wait' pile) TODO"),('pack',None)),
                        (urwid.Text("force (consider the oldest command in the 'Processing...' pile done)"),('pack',None)),
                        (urwid.Text('connect <port> TODO'),('pack',None)),
                        (urwid.Text('buffsize <int> TODO'),('pack',None)),
                        (urwid.Text('debug'),('pack',None)),
                        (urwid.Text('quit'),('pack',None)),
                    ]
            return super().keypress(size, key)

try:
    from hello_world import dummy_compiler
except ImportError:
    print("Info: could not import hello_world.dummy_compiler")
    def dummy_compiler( data, ttable = None, oddLine = True ):
        return [data], [None for _ in range(len(data))]

def search_and_highlight( needle, stack, widget = tuple, target = print ):
    #stack = [s[::-1] for s in stack[::-1].split('\t',1)[::-1]]
    cmd, desc = stack.split('\t',1)
    if all(n in desc for n in needle):
        out, flags = dummy_compiler( desc, needle )
        desc = []
        j = 0
        for i in range(len(out)):
            if flags[i]:
                #desc += fore_text(out[i],color)
                desc.append( ('', out[i] ) )
            else:
                if j%2:
                    #desc += fore_text(out[i],HL0)
                    desc.append( ('HL0', out[i] ) )
                else:
                    #desc += fore_text(out[i],HL1)
                    desc.append( ('HL1', out[i] ) )
                j += 1
        #raise Exception(widget, cmd, desc)
        target( widget( (cmd, desc) ) )


def redraw_tick(main_loop, _data = None):
    """ copies pile changes to their widgets and redraws, at most every REDRAW_INTERVAL """
    changed = UI_CHANGED[0]
    for view in (ack_pile, wip_pile, wai_pile, *gcode_piles.values()):
        changed = view.sync() or changed
    if changed:
        UI_CHANGED[0] = False
        main_loop.draw_screen()
    main_loop.set_alarm_in(REDRAW_INTERVAL, redraw_tick)


async def run_machine():
    try:
        await machine.connect()
    except Exception as e:
        logger.error(f"could not connect to {machine}: {e}")
        machine_status.set_text(('status_ERR', machine_status.text))
        show_message(('error', f"could not connect to {machine}: {e}"))
        return
    async for event in machine.receive():
        try:
            handle_event(event)
        except Exception:
            logger.exception(f"while handling {event}")


def main(the_machine, machine_name, maxtemp, gcodes):
    global loop, machine, edit, ack_pile, wip_pile, wai_pile, machine_pos, messages, tbars, info_dic, machine_status, gcode_piles, cmd_pile, editmap

    machine = the_machine
    edit = urwid.Edit(('prompt',">>> "))

    div = urwid.Divider('-')

    ack_pile = AckPile( 'ACK Pile', display_size=DISP_ACK_LEN, initial=commands_ack )
    wip_pile = WipPile( 'Processing...', display_size=DISP_WIP_LEN )   # this is WIP pile, instructions have been sent to the machine but not acked yet
    wai_pile = WaitPile( 'User input pile', commands_wai, display_size=DISP_WAI_LEN )

    gcode_piles = {}
    for gcode in gcodes or []:
        logger.info(f"Loading file: {gcode}")
        with open(gcode, encoding='utf-8', errors='replace') as g:
            gcode_piles[gcode] = WaitPile( gcode, [line.rstrip('\n').replace('\t', ' ') for line in g if line.strip()], display_size=DISP_WAI_LEN )

    all_wai = urwid.Columns([wai_pile.widget, *[pile.widget for pile in gcode_piles.values()]])

    editmap = urwid.AttrMap( UserInput(edit), 'prompt' )
    cmd_pile = urwid.Pile([ ack_pile.widget, wip_pile.widget, all_wai, editmap ], focus_item=3)

    machine_pos = urwid.Text("")

    class AbsoluteBar(urwid.ProgressBar):
        def __init__(self, *args, prefix = '', suffix = '°C', **kwargs):
            super().__init__(*args, **kwargs)
            self.prefix = prefix
            self.suffix = suffix

        def get_text(self):
            return self.prefix + str(self.current) + self.suffix

    # TODO make this more dynamic, from config settings
    tbars = {
        'T': [
                AbsoluteBar('', 'pb_pwr', done = maxtemp[1], prefix = 'pwr: ', suffix ='%' ), # power setting
                AbsoluteBar('', 'pb_tgt', done = maxtemp[0], prefix = 'set: ' ), # target temperature
                AbsoluteBar('', 'pb_temp', done = maxtemp[0], prefix = 'read: ' ), # current temperature
            ],
        'B': [
                AbsoluteBar('', 'pb_pwr', done = maxtemp[1], prefix = 'pwr: ', suffix ='%' ),
                AbsoluteBar('', 'pb_tgt', done = maxtemp[0], prefix = 'set: ' ),
                AbsoluteBar('', 'pb_temp', done = maxtemp[0], prefix = 'read: ' ),
            ],
    }


    # temperature bars
    def temps_pile(dic):
        lst = []
        for k in dic.keys():
            lst.append( urwid.Text(k))
            lst.extend( dic[k] )
        return urwid.Pile( lst )

    info_dic = urwid.Pile([urwid.Text(PROGHELP)])
    machine_status = urwid.Text(('status_UNK', ' '+machine_name+' '), 'center')
    messages = urwid.Pile([])
    context_pile = urwid.Pile([
            machine_status, div,
            machine_pos, div,
            temps_pile(tbars), div,
            info_dic, div,
            messages,
        ])

    cols = urwid.Columns([cmd_pile,context_pile])

    filler = urwid.Filler(cols, "top")
    frame  = urwid.Frame(filler, header=titlemap)

    # machine I/O and the UI share one asyncio loop: no threads, no watch_pipe
    aloop = asyncio.new_event_loop()
    asyncio.set_event_loop(aloop)
    loop = urwid.MainLoop(frame, palette, event_loop=urwid.AsyncioEventLoop(loop=aloop))
    aloop.create_task(run_machine())
    loop.set_alarm_in(REDRAW_INTERVAL, redraw_tick)
    try:
        loop.run()
    finally:
        try:
            aloop.run_until_complete(machine.close())
        except RuntimeError:    # loop already closed
            pass


def read_config(path, args):
    """ returns (machine_name, serial_port, baudrate, maxtemp) ; fills valid_commands """
    name, port, baudrate, maxtemp = 'machine', args.port, args.baudrate, [300, 127]
    with open(path) as machineconf:
        while True:
            raw = machineconf.readline()
            if raw == '':
                break   # EOF without '# G-Code starts here'
            line = raw.split('=', 1)
            match line[0]:
                case 'machine_name':
                    name = line[1].rstrip('\n')
                case 'serial_port':
                    port = line[1].rstrip('\n') if args.port is None else args.port
                case 'baudrate':
                    baudrate = int(line[1].rstrip('\n')) if args.baudrate is None else args.baudrate
                case 'maxtemp':
                    maxtemp = [int(i) for i in line[1].rstrip('\n').split(',')]
                case '# G-Code starts here\n':
                    break
                case other:
                    if not line[0].startswith('#') and line[0] != '\n':
                        logger.info(f"unrecognized config option: {line}")

        for line in machineconf.readlines():
            if not line.startswith('#') and '=' in line:
                command, desc = line.rstrip('\n').split('=', 1)
                valid_commands[command] = desc
                #logger.info("GOT COMMAND:",command,desc)
    return name, port, baudrate, maxtemp


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(
        prog=PROGNAME,
        description=PROGDESC,
    )
    # TODO several peers at once (trackers)
    parser.add_argument("-c", "--config", help="machine configuration", default = None, metavar="file")
    parser.add_argument("-g", "--gcode", help="gcode to preload", default = None, metavar="file", nargs='*')
    parser.add_argument("-p", "--port", default = None, help="serial port override", metavar="device")
    parser.add_argument("-b", "--baudrate", default = None, type=int, help="baud rate override", metavar="int")
    parser.add_argument("--gp", default = None, help="drive the machine through `gp` running on this host instead of a serial port", metavar="host")
    parser.add_argument("--gp-port", default = 7000, type=int, help="gp control port (7000)", metavar="int")
    parser.add_argument("--gp-stream-port", default = 7001, type=int, help="gp stream port (7001)", metavar="int")
    parser.add_argument("--gp-window", default = 2000, type=int, help="print lines sent to gp ahead of their 'ok' (2000) ; keep it below gp's --readahead", metavar="int")
    parser.add_argument("--echo", default = None, type=float, nargs='?', const=.05, help="no machine: every command is acked after DELAY seconds (testing)", metavar="delay")

    parser.add_argument("--log-level", default = None, help="log level", metavar="str")
    # TODO doesn't seem to work with config file
    #parser.add_argument("-l", "--log", default = '/var/log/GWiz/GWiz.log', help="write log to file", metavar="file")
    #parser.add_argument("--log-mode", default = 'a', help="open log in mode [w|a]", metavar="str")

    parser.add_argument("-o", "--out", default = None, help="write machine I/O to file", metavar="file")
    parser.add_argument("--out-level", default = 'DEBUG', help="machine output level", metavar="str")
    #TODO parser.add_argument("--out-mode", default = 'w', help="open machine output file in mode [w|a]", metavar="str")

    args = parser.parse_args()
    #out_formatter = logging.Formatter('%(levelname)s\t%(message)s')    # keep for debugging..
    out_formatter = logging.Formatter('%(message)s')

    if args.log_level:
        logger.setLevel(args.log_level)
    logger.debug(f"Logging initialized: {__name__}")

    serial_port, baudrate, maxtemp = args.port, args.baudrate, [300, 127]
    if args.config is None:
        logger.info('no machine configuration specified with "--config"')
    else:
        machine_name, serial_port, baudrate, maxtemp = read_config(args.config, args)

    result = logging.getLogger(machine_name)    # TODO looks like this inherits from root logger because it seems to use handler_streamHandler that prints CRITICAL messages on stderr and always
    f_handler = logging.FileHandler( machine_name+'.out' if args.out is None else args.out )
    f_handler.setFormatter( out_formatter )
    result.addHandler(f_handler)
    result.setLevel(args.out_level)
    result.info(f";{time.strftime('%Y-%m-%dT%H:%M:%S%z')}:Logging initialized for {machine_name}")

    # Validate GCODE input
    for gcode in args.gcode or []:
        if not os.path.exists(gcode):
            logger.critical(f"{gcode} does not exist.")
            sys.exit(f"{gcode} does not exist.")
        elif not os.path.isfile(gcode):
            logger.critical(f"{gcode} is not a file.")
            sys.exit(f"{gcode} is not a file.")
        elif not gcode.strip().lower().endswith((".gcode", ".g")):
            logger.critical(f"{gcode} does not have .gcode extension.")
            sys.exit(f"{gcode} does not have .gcode extension.")

    if args.echo is not None:
        from trackers.test_trackers import EchoTracker
        the_machine = EchoTracker(echo_delay=args.echo)
        connection = f"echo ({args.echo}s)"
    elif args.gp is not None:
        from machine import TcpMachine
        the_machine = TcpMachine(machine_name, args.gp, args.gp_port, args.gp_stream_port, window=args.gp_window, name=machine_name)
        connection = f"gp on {args.gp}:{args.gp_port}/{args.gp_stream_port}"
    else:
        if serial_port is None:
            sys.exit("no serial port: use --config, --port, --gp or --echo")
        from machine import SerialMachine
        the_machine = SerialMachine(machine_name, serial_port, baudrate or 115200, name=machine_name)
        connection = f"{serial_port} @ {baudrate}"

    for line in BANNER.split('\n'):
        logger.info(line)
    termwidth = 80
    for line in f"""{termwidth*'='}
    Machine name: {machine_name}
    Connection: {connection}
    G-Code: {args.gcode}
{termwidth*'='}""".split('\n'):
        logger.info(line)

    main(
        the_machine,
        machine_name,
        maxtemp,
        args.gcode,
    )
