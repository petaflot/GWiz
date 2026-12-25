```
      ╻ ╻      ┏━╸   ┏━╸┏━┓╺┳┓┏━╸   ╻ ╻╻╺━┓┏━┓┏━┓╺┳┓      ╻ ╻
   ╺━╸╺╋╸╺━╸   ┃╺┓╺━╸┃  ┃ ┃ ┃┃┣╸    ┃╻┃┃┏━┛┣━┫┣┳┛ ┃┃   ╺━╸╺╋╸╺━╸
      ╹ ╹      ┗━┛   ┗━╸┗━┛╺┻┛┗━╸   ┗┻┛╹┗━╸╹ ╹╹┗╸╺┻┛      ╹ ╹
```
GWiz is an advanced gcode *"man-in-the-middleware"* that aims to make it comfortable to tune a machine (initial tuning and config) as well as tuning complicated prints[^print], including keeping track of all changes to a print in order to replay and gradually improve the prints. In the near future, it should enable synchronised collaborative work on an arbitrary number of machines.

## gp

This repository also include a command-line utility `gp` to pipe gcode from files or stdin to a machine ; unlike most similar utilities that can be found at the time of this writing, `gp` doesn't use the naive approach of *"I send a command and wait for an answer before sending the next command"* but instead uses threading for async read/writes. With quite a bit of effort required by what can be considered suboptimal conditions (transmission errors, faulty hardare, arguable design choices at many different levels) and a few workarounds, `gp` was finally able to pipe commands to the machine at very high rates on a quite slow CPU (*BTT CB1*) and always recover from errors (except for spurious reboots of a what seems to be a defective microcontroller). Very recently, support was added for a listening TCP server that allows command injection (such as in infamous `M108` and control et the some variables and states of the program. The last feature added was a method to resume prints at the precise command this happened (typically in case of microcontroller reboots) that takes into account the state of Marlin's planner buffer.

Testing was done with a fairly basic command-line client (see `tcp-client.py` that, also not more than a few lines, does have support for pre-recorded and dynamic macros.

### gp as a network print server

`gp` can run alone on the printer's host (eg. the CB1) while G-code comes from another machine over the network:

```
# on the printer's host: no file, serve TCP clients only
./gp -c configs/killerwhale.conf
# from anywhere on the LAN (send `go` on the control port first, or start gp with --go)
cat part.gcode | nc -N killerwhale 7001
# or drive it with GWiz
./GWiz.py -c configs/killerwhale.conf --gp killerwhale -g part.gcode
```

- **control port** (7000, `--tcp-port`): `go`, `pause`, `hot`, `info`, `ping`, `buffsize=<int>`, or G-code that is sent ahead of queued print lines (`M108`, babystepping, feedrate...)
- **stream port** (7001, `--stream-port`): G-code lines sent with the same buffer accounting as files. Up to `--readahead` lines (4000) are queued on the printer's side to ride out network stalls (Wi-Fi) ; beyond that `gp` stops reading the socket and TCP slows the sender down. One stream client at a time. If it goes away, queued lines are still printed ; a new client is greeted with `#gp hello ... lines_received=N` and should continue from line N+1. A line cut by a disconnection is never sent.
- both ports receive every machine line prefixed with `<`. `ok` lines say which command they acknowledge: `<ok P15 B3 @S123` (stream line 123), `@I<client>.<n>` (n-th command of a control client), `@F<n>` (file line), `@-` (unknown). Messages from `gp` itself start with `#gp `.
- on a serial failure the last commands sent are written to `log/gp_resume_window.gcode` and reported to clients (`#gp crash ...`)
- serial I/O is event-driven: a line goes out as soon as an `ok` frees a slot in the machine's buffer (there used to be a 15 ms pause after each line, which capped `gp` at ~50 commands/s)
- no authentication: LAN use only

### ⚠ HARDWARE TESTS REQUIRED

The changes of 2026-12 (TCP stream port, replies to clients, event-driven serial I/O without
the 15 ms pause per line, serial reads in a thread, GWiz `--gp`) were **only tested against a
simulated Marlin** (pty, 4-slot command buffer, overflow detection). No printer was available.
Go through this list before trusting a long print, and remove this section once done.

1. **Old workflow unchanged**: `./gp -c <conf> -g part.gcode`, then `go` from `tcp_client.py` ; the print must be identical to one made with the previous `gp`.
2. **No garbled commands at full speed**: without the 15 ms pause, `gp` sends as fast as the buffer accounting allows. Print a file with many short segments and look in `gp`'s output and `log/GWiz.log` for `echo:Unknown command`, `Error:`, `serial (or Marlin?) bug`, `#gp resync` or `was waiting in vain`. Any of these means the machine's RX buffer overflowed, ie. the accounting overcommits: suspect the startup value (`BUFFSIZE` is initialised to B from the first ADVANCED_OK, then incremented once more by the same `ok`) before suspecting speed.
3. **No starvation**: during that print, `planner buffer is starving` must not show up (it may at the very start or after pauses) and there must be no stutter on short segments ; compare with the old `gp`.
4. **CPU on the CB1**: `top` while idle (gp should be near 0%, it no longer polls) and while printing.
5. **Heating detection** (no more `hot` needed): print a sliced file containing `M190`/`M109` *without* `M155` auto-report. `gp` must log `Machine is heating...` during the wait, then `Machine is hot! (...)` and carry on by itself. The reason in parentheses says what ended the wait: `W:0`, or `ok for @F<line>` (the `ok` of the heating command, the reliable signal). Check also that nothing is sent during the wait.
6. **Control port during a print**: `M220 S50`, `M290 Z.05`, `M108` while heating (`M109`), `pause`/`go` ; each must act within a second and the print must carry on afterwards (no stall).
7. **Stream port**: `cat part.gcode | nc -N <cb1> 7001` (with `--go` or `go`), then the same with `./GWiz.py -c <conf> --gp <cb1> -g part.gcode` and `:run`.
8. **Network loss**: during a streamed print, cut the network (cable or Wi-Fi) for a few seconds: `gp` keeps printing from its read-ahead ; on reconnection GWiz resends what `gp` didn't get, and the print continues without missing or doubled lines. Also cut it long enough to drain the read-ahead: `gp` waits ; check the print resumes correctly.
9. **Serial failure**: unplug USB or reset the board during a print: `gp` prints a crash summary, writes `log/gp_resume_window.gcode` and clients get `#gp crash ...`.
10. **GWiz directly on serial** (no `gp`): `./GWiz.py -c <conf> -g part.gcode`, `:run` ; temperatures, positions and unknown commands still show up.
11. **`trackers/__init__.py`** links to `esp-wifi-io/tracker.py`, which was not readable during development: check GWiz starts with the real `MessageTracker` (`machine/connection.py` falls back to a stub only if the import fails).

### TODO

* allow reading from an open file without closing it, like `tail` does
* more testing, fixing or working around a few strange but not fatal bugs

## GWiz

GWiz sort-of competes with [pronsole](https://github.com/kliment/Printrun) but it aims to be lighter, more flexible, more user-friendly. GWiz requires very few dependencies and uses [urwid](http://urwid.org/) as a toolkit, which allows a GUI-like feeling in a terminal or remote shell (ssh).

On slow hosts like a CB1, run GWiz on a desktop or laptop and let `gp` talk to the printer (`--gp <host>`, see above). Piles only rebuild the rows that change and the screen is redrawn at most 10 times per second.

This program moves gcode instructions from the developper's mind (or G-Code file, pile 'zero') sequentially to a number of other piles:

- *WAIT* pile: instructions that are scheduled to be sent to the machine, but the machine's buffer is full (or we artificially throttle them[^throttle])
- *WIP* pile : instructions that have been sent to the machine's buffer, no ack or error message is available yet
- *ACK* pile : the last pile, instructions have been processed by the machine ; they have either an 'ok' message or an error message attached. This pile also contains most messages sent by the machine and user comments.


Other notable features include:
- searchable list of gcode commands by description (list set in machine config) ; in the future it will also display command usage (auto-fetched from firmware doc)
- a silly MIDI-to-M300 converted that is clueless about rythm so you can play your favorite tunes on your device's speaker

more info in the `proghelp.py` file (or when running the program itself).

### TODO

* TCP communication with peers (collaborative work) ; talking to `gp` is done
* a few improvements on the interface

# How to run GWiz

for example
```
./GWiz.py -c machine.conf -g part0.gcode part1.gcode 2>/tmp/gwiz.log
```

- `--gp <host>`: drive the machine through `gp` on that host instead of a serial port (`--gp-port`, `--gp-stream-port`, `--gp-window`)
- `--echo [delay]`: no machine, every command is acknowledged after `delay` seconds (testing)

and simultaneously running
```
tail -f /tmp/gwiz.log
```
in another term for debug output should this be required.

# Note

G-Code Wizard is in early development stage.

# Screenshot

![static/GWiz.jpg](static/GWiz.jpg)

GWiz playing the Tetris theme while the user is searching for commands with a description contains the words terms `hot` and `tem`.


[^print]: prints or any other program sent to a machine
[^throttle]: reducing the number of commands in the machine buffer has a number of use cases, for example to allow insertion of other instructions or aborting/pausing prints faster: this is most useful during machine tuning. See `buffsize` command - or to be able to stop a print faster 
