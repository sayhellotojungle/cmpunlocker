# Idle HBM power

An idle CMP 170HX draws over 40 W, and most of that is HBM2E being refreshed at the rate it
is refreshed at when it is serving a job: the card's VBIOS carries one performance level, so
nothing ever asks the memory PLL to come down and GSP-RM has no low power state to ask for
one either. That single level is not an inference from what the tools print: the table is
decoded from the card itself under
[What the card's performance table says](#what-the-cards-performance-table-says). The
unlocked parts of this driver change what the card *reports* and what it *addresses*; none of
them changes that, so an idle card has gone on paying full refresh rate forever.

This feature stops that, with a module and a keeper. The patched driver opens two privilege
masks during GSP bootstrap and then never touches the memory PLL again, so the decision has to
be made repeatedly, by something that is still running: `driver/hbm-pm/cmp_hbm_pm.c` watches the
activity counters GSP-RM already keeps armed, and `tools/hbm-lease.py` asks the driver once a
second whether anything is using each card. When the counters have seen nothing for a while
*and* the keeper says the card is unclaimed, the module moves the memory PLL to a low
coefficient, and moves it back the moment either of them says otherwise.

The module registers the two CMP 170HX ids and `0x20b5`, the id a CMP carrying an A100 80GB
PCIe VBIOS enumerates as; see [A card that presents itself as an A100](A100.md). Nothing here
assumes a busy clock, because the busy coefficient is read off each card and a transition is
refused when the idle target does not sit below it.

The two halves are not redundant with each other, and neither is redundant with the card's own
wattmeter. The counters can go silent for seconds on a card that is saturated, so they can stop a
switch and cannot license one: silence from a counter is not evidence of an idle card. What they do
see is the *onset* of work -- the first sample after a request carries the request -- so a card that
is down and gets asked for something is back at its busy clock within one poll. The keeper covers
what the counters cannot, because it reads the one signal that separates a serving card from a
resting one.

The hardware sequence is ported from `gpu-unlock 3.0.0-beta` (GPL-2.0-only,
[Zagitta/gpu-unlock](https://github.com/Zagitta/gpu-unlock/tree/3.0.0-beta)), where the same
path is reported to take an idle CMP 170HX from about 40 W to about 23 W. What this driver adds is the
judgement about when to take that path, and what it delivers is about a third of an idle card's draw on
each governed card -- see [Measuring it](#measuring-it) for the four columns and for why the comparison
has to be made inside one boot. A card with something holding it, including a serving engine that is
resident and at rest, earns the same saving: a loaded card is not a card that has to stay up. A wrong
judgement costs a request about twice as long, served correctly, with its uncorrected ECC count unmoved.
One cost sits above that, and it belongs to the hardware handshake rather than to the judgement: a
release of the framebuffer stop that does not take leaves GSP-RM without a route to its own memory, and
the card needs a GPU reset. What bounds it is in
[How it fails](#how-it-fails).

That upstream has two halves, and this page is about only one of them. The HBM clock policy
below is its memory-PLL path; the other half adds an idle performance level — a P8 row — to the
VBIOS' perf table, and it is the half this repository investigated and did not adopt, at length,
in [Why this does not also add a P8](#why-this-does-not-also-add-a-p8).

## Enable or disable

```bash
sudo ./install.sh                 # on, like the wide layout and the fused link speed
sudo ./install.sh --no-hbm-pm     # leave every card at the clock it boots to
```

`CMPUNLOCKER_HBM_PM=0` is the environment spelling, and `driver/build.sh` accepts it
directly. The feature has three halves and the three are deliberately separable:

| Half | Written by | What it does |
| --- | --- | --- |
| The key | `driver/build.sh`, as `CMPEnableHbmPm=1` in `NVreg_RegistryDwords` | tells the booter to widen the FBPA refresh block and the memory PLL |
| The module | `tools/hbm-pm-setup.sh`, as `/lib/modules/$(uname -r)/updates/cmpunlocker/cmp_hbm_pm.ko` | holds the veto and performs the switch, at run time, on a card somebody has told it is unclaimed |
| The keeper | `tools/hbm-pm-setup.sh`, as `/usr/local/lib/cmpunlocker/hbm-lease.py` and `cmp-hbm-lease.service` | asks the driver which cards nobody is using, once a second, and holds the permission |

Deleting the key without rebuilding is enough to make the governor harmless: the masks stay
closed, the module reads one word, reports `refresh access closed` once per card and leaves
the card on the clock it booted with. Deleting the module without touching the key is also
safe, and is what `--no-hbm-pm` on a machine that already has a built driver amounts to: two
masks are opened that nothing writes through. The key is read during GSP bootstrap, so
changing it takes a driver reload or a reboot, not a `modprobe -r`.

Stopping the keeper is the interesting case, because it is the one that happens by accident
when a unit fails to start or a machine comes up without the driver ready. The lease expires
after `lease_ms` and every card returns to the busy clock, which is the outcome the feature is
designed to degrade to rather than the one it is designed to reach. Nothing has to notice:
the status file says `lease stale` or `lease none` on each card line, and the governor cannot
be argued out of that by anything the counters report.

The installer runs `tools/hbm-pm-setup.sh` as its own step, after the patched modules are
installed. A governor that will not build, or will not load, is reported and does not fail
the install: the card is left on the clock a machine without this feature is on anyway. The
setup script itself exits non-zero in that case, so running it by hand says the same thing
twice rather than reporting success for a module that is not running. It also checks that the
keeper actually got an answer out of the cards, since a feature whose other half is not
running is indistinguishable on a wattmeter from one that is working.

## What it does, in the order the hardware requires

NVIDIA's own HBM clock-switch path, run from the host:

1. Ask the framebuffer to stop (`NV_PFB_STOP_REQUEST`) and wait for the acknowledge. Nothing
   may be moving the memory while the clock moves, and this is the handshake firmware uses
   for the same purpose, so it is shared with RM rather than claimed. The ask is preceded by
   eight reads of the PLL status register, which have to come back inside a quarter of a
   millisecond: that is the last point at which a card that has stopped answering the
   aperture can be refused without having had anything taken from it.
2. Lengthen the refresh interval in every FBPA's refresh block, while the memory clock is
   still the busy one, so the interval in nanoseconds is already the right one for the clock
   the card is about to run at.
3. Move the PLL coefficients — `NV_PFB_PLL_CFG` and `NV_PFB_PLL_COEFF` — through the
   serial-privilege aperture (`0x98bc90`/`0x98bc98`) inside a `NV_PTIMER_PRI_FENCE_ACQUIRE`
   window, with the post divider bypassed when it changes. Bypassing is what keeps the VCO
   and the trained delay lines: the M divider is left alone, so the idle clock is a pair of
   dividers rather than a frequency, and the loop never has to re-lock from nothing.
4. Shorten the refresh interval again, for the clock the card is now running at.
5. Force one refresh by software, release the fence, and clear the stop request.

Going back up is the same sequence with the saved values, and it happens on the next sample
that sees traffic. It is the direction that can cost the card rather than the clock: a stop that
is still held leaves GSP-RM without a route to its own memory, its RPCs start timing out, and the
card ends up needing a reset. So the way back waits with the same graded patience the stop does —
a millisecond of spinning at the request word, then about twenty milliseconds of sleeping
with the clear re-asserted on every round — and a failure is reported as whichever of the two
handshake words stopped moving. The request word is a level, merged across every holder of the
stop, and this module shares it with firmware: it can say the stop has not been released, and it
cannot say that it never will be. A release that fails anyway takes the card out of the
governor's hands and leaves the release owed — six further attempts on a bounded ladder, after
which a GPU reset is what remains. See [How it fails](#how-it-fails).

Everything between the stop and that clear is on a clock: the transition arms a budget when the
stop is granted, disarms it when the release is asked for, and every wait inside the window takes
the shorter of itself and it, because the time is not this module's to spend. The bounds the waits
carried before it were each their own, which is what makes a transition that never finished possible
to miss: none of them is individually the thing that was waiting.

That is also why a failed release is not retried once per poll, and why the port this came from
has that branch removed: it kept the stop held after a failed release, reasoning that a card on an
unknown memory clock is worse than a card out of service, and against the alternative that is
backwards. An unknown PLL is a card the next driver reload fixes; a framebuffer nobody can start
is a card the operator fixes with a reset. Holding one against a card that can no longer answer buys
nothing but the time the client is locked out, which is why the retries are a bounded ladder here and
not a poll loop.

The idle decision is taken from two sources that are not allowed to take each other's word, because
neither can answer the other's question: the counters cannot tell an idle card from a saturated one,
and userspace cannot see a memory access at all.

The counters are the veto. The module borrows whichever counters GSP-RM already has armed, as
long as between them they cover the graphics engine, the copy engines and the framebuffer
request path, and it trusts a counter only when the five words describing it are unchanged
across the read of its count and say that firmware armed it. Any movement in any of them, at
any magnitude, means the card is working — including the counter that only completes the
coverage set and ticks itself, which is what the earlier attempt to filter out here got wrong.
A card whose firmware arms nothing useful is a card the veto can never lift, so the governor
stays out and the card stays busy. The veto is asked on both directions, before the stop and again
after it: the idle direction is entered from a card that has been reported quiet for a whole
second, and the wake is the only transition that ever starts while something is using the memory,
so it is the one that needs the second look rather than the one that can do without it.

The lease is the permission, and it comes from userspace: `tools/hbm-lease.py` asks the driver
through NVML the three questions the kernel cannot answer on this chip — utilisation, power
draw, and whether any process holds the card — and writes a per-card verdict to
`/sys/kernel/cmp_hbm_pm/lease` once a second. The module acts on it only when it is present,
fresh within `lease_ms`, well formed, says `quiet`, has been said more than once in a row, and
has held that way for the whole `idle_ms` window. The borrowed counters are not a substitute for
it: they go still on cards that are serving, so a counter can wake a card and can confirm one that
the keeper already called quiet, and neither answer on its own licenses a sleep.

`dmesg` prints which counters were borrowed and what each watches, and the status file reports
`active`, the largest `deltas` each ever saw, and the lease as it was received, so neither
half of the decision is something a reader has to take on faith.

## The knobs

Eleven of the twelve are runtime-writable under `/sys/module/cmp_hbm_pm/parameters/`, and writing
any of them reschedules the poll immediately, so a measurement does not need a reload. The
twelfth decides which cards the module takes at all and is read at load.

| Knob | Default | What it is |
| --- | --- | --- |
| `govern_a100` | `Y` | Whether a card answering to the A100 80GB PCIe id, `0x20b5`, is governed as well as the two CMP SKUs. Read at load: `options cmp_hbm_pm govern_a100=0` in `/etc/modprobe.d`, then reload the module. The premise is the same single performance level and single memory PLL, and the busy clock is read from the card either way; what the idle clock costs such a card is what this option exists to decline. See docs/A100.md. |
| `enable` | `Y` | Governor at all. `N` restores every card and stops polling; it is the same switch as `--no-hbm-pm`, without a rebuild. |
| `mode` | `0` | `0` auto. `1` pins the busy clock and `2` pins the idle clock: both stop the governor, and both exist so a wattmeter reading can be attributed to the card rather than to a policy. |
| `poll_ms` | `20` | Milliseconds between activity samples. |
| `idle_ms` | `1000` | Milliseconds during which nothing at all may be seen on the borrowed counters before the clock drops. A serving card leaves those counters still for seconds at a time, at any utilisation, so a window of a few hundred milliseconds is a window a working card can sit inside; the window has to be long enough that silence and idleness are the same statement. What a second costs is one second of the idle clock after a card has genuinely gone quiet. |
| `lease_ms` | `3000` | How stale the keeper's answer may be before it counts as the answer it did not give. `0` waives the lease and leaves the counters as the only evidence: a bench setting for pricing the keeper, printed as `lease waived` on every card line. On a machine anybody uses, waiving it permits switches the lease exists to prevent. |
| `idle_ndiv` | `20` | PLL N divider while idle. The clock is `27 MHz * ndiv / mdiv / pldiv`, with `mdiv` the card's own. |
| `idle_pldiv` | `1` | PLL post divider while idle. Changing it is the case that needs the bypass, and so the one that costs a few more microseconds. |
| `idle_refresh` | `48` | Refresh interval while idle, in units of eight busy-clock periods. Too small and the memory draws refresh current for nothing; 0 is refused. |
| `live_clock` | `N` | Change the memory clock with the framebuffer left running instead of NVIDIA's stop/retune/release sequence. The stop's ACK reports that the controllers may be stopped, which says nothing about the client: a request that arrives between that ACK and the release has no memory to read until the clock comes back. Changing the clock around a running framebuffer closes that window rather than shortening it, so a card can take the idle clock while an engine is loaded on it, which is the only case where the idle clock is worth having. What it pays is the guarantee the stop exists to give: with the framebuffer running, the PLL is retuned with traffic live. The `transition=` field of the registration line says which of the two a loaded module will do, and `/etc/modprobe.d` is where the choice is kept across a reboot. |
| `wake_events` | `0` | Events one sample of a borrowed counter has to report before the governor calls that movement work. `0`, the loaded default, is the strict rule: one event refuses the card, which costs nothing on a card nobody holds. The keeper raises it to `resident_wake_events` when it arms the resident rule, and refuses to arm that rule if the governor will not take the floor. The floor is a threshold on one sample, not a running total: a movement under it is spent and the baseline advances past it, because a baseline that only accepted readings move turns a floor into a delay and a delay into a wake every few rounds. What still sees a real workload too small for the floor is shape rather than count: a counter that moves in every one of four consecutive samples is work at any size. Above `1<<20` the write is refused: a floor that high is one no request reaches, so it is the counters' veto switched off by a policy write rather than a looser policy. What the keeper arms, 8192, is set between the two movements it has to separate -- more than one keeper round makes, less than the smallest request makes. |
| `log_transitions` | `N` | Print each switch as it happens, with the clock it moved to, the two framebuffer handshake registers around it, why a wake happened when the counters did not explain it (`because idle lease stale`), and how long the register sequence took. Off by default: the kernel log is a small buffer this machine shares with every other module, and a card that switches twice a minute for a day spends it on its own state changes and pushes the boot context out of reach of the next debugging session. `switches`, `declines` and `errors` are the audit, and a switch far slower than a normal one prints whatever this says. |

The keeper's own numbers are not knobs: `interval_s`, `window`, `util_floor_pct`, `power_floor_mw`,
`clients_veto`, `peer_veto` and `resident_wake_events` live in `common/constants.yaml` under
`unlocks.hbm_pm.keeper`, next to every other number in this feature, and `tools/hbm-lease.py` reads
them from there. The file it read them from, the floors in force, and the two rules it is applying --
to a client on the card, and to a busy neighbour -- make up the first lines the keeper writes to its
journal; a keeper that cannot read them refuses to run, which leaves every card on its busy clock.

`interval_s` is not a tuning knob either, and shortening it is not a way to save more: every round
is three NVML calls per card, and on GSP-RM each one is an RPC into the firmware that shares its
serialised path with a workload's launches. A keeper polling faster than that spends a serving
process's firmware bandwidth on a poller's accuracy, which is a cost the idle clock never pays back.
The rate is therefore a limit rather than a preference: one keeper per machine, and do not raise its
rate on a box somebody is using. `--loop` takes `/run/cmp-hbm-lease.lock` and refuses to start beside
another instance.

The counter floor lives in the module, so a `modprobe -r cmp_hbm_pm` resets `wake_events` to zero
while the keeper keeps running. The keeper re-reads the parameter every round and restores it when
it has been lost; until then, that round uses the strict client rule. `tools/hbm-pm-setup.sh` stops
the old keeper and unloads the old module before installing a new one.

## Reading what it is doing

```bash
cat /sys/kernel/cmp_hbm_pm/status
systemctl status cmp-hbm-lease.service
dmesg | grep cmp_hbm_pm
```

The status file starts with the policy in effect and then one line per card. The two below are the
two states worth recognising: the first is a card somebody holds with no request in flight, the
second a card the keeper has granted the low clock to.

```
mode=auto enable=1 idle_ms=1000 poll_ms=20 lease_ms=3000 idle_ndiv=20 idle_pldiv=1 idle_refresh=48
0000:05:00.0 1728 MHz busy, 540 MHz idle target, busy, quiet 15856 ms, counters 0x3 active 0x0 deltas 15147986/7772554, switches 10 declines 18 errors 0, lease 88 ms busy clients1, fb 0x3ffffc00/0x501408, idle lease refused: the keeper reports work on the card
0000:06:00.0 1728 MHz busy, 540 MHz idle target, idle, quiet 240340 ms, counters 0x3 active 0x0 deltas 0/0, switches 3 declines 3 errors 0, lease 474 ms quiet clients0,util0,power29W, fb 0x3ffffc00/0x501408, ok
```

`busy` means the card is at the clock it booted with, `idle` that it is at the target, and
`fb-stopped` that this module is holding the framebuffer path out of service. On its own that
is a transition in progress. Next to `halted` it is the state to act on: the module asked for
the stop, could not get it back, and has taken that card out of the governor's hands; see
[How it fails](#how-it-fails). `halted` says which kind of halt it is, and the two kinds want
different things of a reader. `halted release owed 3/6` means the release is still being asked
for, on a ladder of 1 s, 2 s, 5 s, 10 s, 30 s, 30 s, and a card that gives its framebuffer back is
un-halted and read again from its own registers. A bare `halted` means the ladder is spent or the
stop was never this module's, and nothing will change until the card is reset — and a reset
returns the card to the driver without lifting the halt, so that card serves traffic at its busy
clock until the module is reloaded, which costs the saving and not the GPU. The two handshake
registers are printed on every card line as `fb`, and repeated in the `KERN_EMERG` line, because
they are the only values that say which side of the handshake stopped answering: the stopped pair
is `0x3ffffc04/0x50140c` against the running `0x3ffffc00/0x501408`, one bit apart on both words.

`counters` is the set of GSP-RM's activity counters this card lets the governor read, `active`
is which of them moved during the last sample, and `deltas` is the largest single-sample
movement each has reported since the card last changed state, in slot order. `deltas` is a
high-water mark, not a rate: it stays where it was through a quiet period, and it is the number
that answers "can these counters see this workload at all" rather than "what is the card doing
now". On this card the borrowed pair is `counter 0 watches 0x380001 0x700000 0x7` and
`counter 1 watches 0x80 0x0 0x0`. A counter moving is evidence of work. A counter being silent is
not evidence of no work -- a card can saturate its memory and leave these counters reading nothing for
seconds -- and nothing in this module decides anything on that direction.

`lease` is the keeper's answer as the governor saw it: how long ago, whether it said `quiet`
or `busy`, whether it has gone `stale`, and the note of what it looked at. `none` means the
keeper has never answered for this card, and that card will not go idle; `waived` means
`lease_ms=0`; `forced` means somebody wrote `force` by hand, which is how `mode=2` is meant to
be reached. `stale` is its own answer: the note beside it is history rather than news, and a
stale `quiet` is not permission, the same as no answer at all. The lease is re-asked for as long
as a card stays at the idle clock, not only on the way in, so a keeper that stops while a card is
idle brings that card back up within `lease_ms` plus one poll rather than leaving it there
indefinitely. Every way the lease can fail is in the same direction: keeper not running, keeper
crashed, card unreadable, answer refused, all leave it drawing full memory power. That is the
trade this feature makes — a broken keeper costs watts, and the counters are not trusted to
have ever cost anything else.

These files answer or they say they could not; they do not wait for a person indefinitely. All
three of them (`status`, `perf_table`, and the writer side of `lease`) walk the same list of
cards, and a read that cannot have it within about two seconds prints `status unavailable` /
`perf table unavailable`, or takes `-EBUSY` in the keeper's case and tries again a second later.
A monitoring script must not be able to become an unkillable task because this module was holding
its own list, which is what those two strings are for.

`flaps` prints on a card line only when it is not zero, and it counts the stays that were not stays:
times the card went to the idle clock and was pulled back before it had been down as long as the
quiet period that earned it, which is the signature of a card that was never idle and is being asked
anyway. Each one defers the next attempt to lower the clock, doubling per consecutive short stay up
to 30 s, and one stay long enough to be real clears the count. It is on the line because `switches`
by itself cannot tell a card that will not stay down from a governor that is broken: a card thrashing
between the two clocks looks like an active machine and saves nothing.

`switches` counts clock moves the module made in either direction, including the one a pinned
`mode` or a policy write causes. It is the audit rather than a pointer into the log: routine
switches are not printed, because the kernel log is a small buffer this machine shares with every
other module and a card that switches twice a minute for a day fills it with its own state changes
-- so a wattmeter column is read against this counter and the `quiet` beside it, and
`log_transitions` is what turns the per-switch record on for a session that has to correlate the
two. `declines` is the card saying not yet, or not on this driver, or the governor refusing
itself for one of the reasons below, counted one per *saying* rather than one per poll: an unleased
card answers `-EAGAIN` every poll, so a count of attempts would be a count of the poll loop, growing
fastest on the healthiest idle card. `errors` is the hardware not confirming something the module
wrote, and it is the number that should stay at zero. It is counted per attempt on purpose, and the
attempts are bounded rather than rate-limited: a failed release costs one per rung of its ladder and
then stops, where a retry-every-poll loop asks a card that has stopped answering until something gives
up and reports an enormous total while it does. A figure climbing here is the alarm either way. The
last reason is printed at the end of the line, and the reasons worth knowing:

| Reason | What it means |
| --- | --- |
| `refresh access closed`, `HBM PLL access closed` | The masks are closed: the driver was built without `CMPEnableHbmPm=1`, or the geometry rewrite's single-point write did not reach every FBPA window. The printed register is the mask that said no, so the two are told apart by reading it. This is what a plain install looks like: the module reads the mask, says so once per card, and leaves the card alone; the frequencies on its line read 0, because it stopped before the point where it reads the PLL. |
| `activity counter unavailable` | Firmware reconfigured a counter mid-read, or is not running one. The governor waits rather than guessing. |
| `activity counter coverage missing` | No armed counter sees engines this card needs to see before it may be called idle. |
| `idle lease absent: no keeper has answered for this card` | The keeper is not running, is not installed, or does not know this card. The card stays at the busy clock; `systemctl status cmp-hbm-lease.service` is where to look, and if it is running, this line means the keeper is failing to read something rather than the machine being unmeasured — its own log names the reading. |
| `idle lease stale` | The keeper stopped answering within `lease_ms`. The value printed is how long it has been silent for, in ms. Same consequence: nothing is allowed to be assumed about a card nobody is reporting on. |
| `idle lease refused: the keeper reports work on the card` | Somebody is using it. This is the lease doing the one job it exists for. |
| `idle lease is too young to be believed` | One report of `quiet` is a sample, not a period. The keeper asks once a second, so the second report is the first one that could have disagreed. |
| `idle lease has not held quiet for the whole idle window` | The verdict flipped to `quiet` partway through `idle_ms`, so the silence the counters vouched for and the silence the keeper vouched for are not the same stretch of time. The value is how long it has held, in ms. |
| `HBM idle refused: activity at the moment of the stop request` | The counters moved between the sample that decided and the instruction to stop. This is the check that runs last before the write, and it is why the transition did not happen under a card that had just started working. |
| `HBM counter re-armed after FB stop` | Firmware changed what a counter watches after the stop was granted, which is firmware doing something with the memory. The stop is released and the PLL is never touched. |
| `idle transition waiting out the backoff after a failed one` | A transition failed recently and the governor is not hammering the card for one. The value is the current backoff in ms; it doubles up to 5 s and resets as soon as the card is seen working. |
| `wake transition waiting out the backoff after a failed one` | A wake transition failed recently. The next attempt waits for its own backoff, separate from the pause a successful release arms. The value is the current backoff in ms. |
| `waiting for GFW boot` | The card's firmware is not far enough along for a clock switch to be safe. Normal at boot and after a driver reload. |
| `FB stop ACK timeout` | The framebuffer did not acknowledge the stop. The stop request is withdrawn, the PLL is never touched, and the card goes on its backoff. |
| `HBM FB resume request still held`, `HBM FB resume ACK timeout`, `HBM FB resume request unreadable` | The way back failed: the memory is still stopped and this module cannot start it. The card line reads `halted release owed n/6`; `dmesg` has one `KERN_EMERG` line for the halt and one `KERN_WARNING` per attempt, 1 s, 2 s, 5 s, 10 s, 30 s and 30 s apart. The governor is off this card while that ladder runs, and the card's own firmware normally reports it inside the window with `Xid 119`, a timeout waiting for an RPC response. Save `dmesg` first — it is the evidence. A card still halted once the ladder is spent needs a GPU reset (`nvidia-smi -i <index> -r`): reloading the module finds the same stop request held, so a reload is not the remedy, and the reset returns the card to the driver while leaving the halt in place. Retrying every 20 ms rather than on a ladder is what turned one failed release into five minutes of a dead card. |

Any line whose last field is not `ok` came with a register and a value in `dmesg`, and the
rest of the list (`invalid refresh`, `HBM PLL not ready`, `refresh readback mismatch`) is
that kind of answer: the module checked something the hardware did not confirm, put the card
back, and will try again on the next idle period.

### What the card's performance table says

The claim this whole feature rests on — that the card carries one performance level, so nothing
ever asks the memory PLL to come down — is a claim about a table. `/sys/kernel/cmp_hbm_pm/perf_table`
reads that table out of the card instead of inferring it from what `nvidia-smi` chooses to print:
it decodes the VBIOS container sitting in the PROM window of BAR0, by the same walk
`gpu-unlock 3.0` uses to find the image it edits. It writes nothing, to the card or to the image,
and it reads a megabyte of PROM, which is why it is a file of its own rather than more lines in
`status`, where somebody would pay a megabyte to ask what clock a card is at. The copy takes a
runtime-PM reference and the device lock; a suspended, unbound, or busy card answers
`perf table unavailable`.

```
0000:05:00.0 perf table 0x60: 4 rows, 1 states, 3 free, vbios 92.00.6d.00.0a
  P0 id=0xf policy=08 03 00 00 floor MHz: GPC>=210 XBAR>=615 HBM?>=1728 SYS>=630 d4>=27 NVD>=585 d6>=540 d7>=27 d8>=1 HOST>=555
  a generated P8 would lower: GPC XBAR SYS NVD HOST to 135 MHz, leaving the rest of the P0 row alone
  P8 insert: not possible on this image (-95): needs a free first row, exactly one P0, and the policy bytes 08 03 00 00
```

Four things come out of that block, and they are why it is worth a file. **One state in four
rows** is the claim above measured rather than asserted. The domain whose floor is 1728 is the
memory tuple — labelled `HBM?` because the label is earned by matching the clock the governor
reads back off the PLL, not by an offset somebody guessed — and it is the number three
independent paths agree on: the table's floor, the PLL coefficient (`0x14001`, 1728 MHz), and the
single frequency `--query-supported-clocks=memory` reports. The GPC floor of 210 matches the
lowest of the hundred points NVML lists for the graphics domain, which is the same cross-check on
a second domain. And **540 MHz, the idle target this feature drives the memory to, appears
nowhere in the table**: the card has never been told by its own VBIOS to run its memory that
slowly, which is exactly why the feature needs the two widened privilege windows rather than a
request.

A read that costs a megabyte of PROM ought to be seen not to cost the card anything, and it does not:
`switches`, `declines` and `errors` do not move across it, and the read yields the card's lock to a
`status` reader rather than holding it.

## Measuring it

A wattmeter is the only instrument that means anything here. `nvidia-smi` reads this SKU's memory
clock out of the same single performance level the feature works around, so it reports the busy clock
whether the HBM is at that clock or not; the module's own `busy`/`idle` field is the state and the
meter is the evidence. Columns must be taken in one boot, from one sensor, with nothing else on the
machine: idle against idle across a reboot is not a comparison, because leakage in HBM2E in a card
that has been serving a job for hours is worth more than the refresh rate being saved.

| Column | Configuration | What it establishes |
| --- | --- | --- |
| C | `rmmod cmp_hbm_pm` | the reference: what the card draws with nothing governing it |
| A | `insmod`, keeper not running | the resident cost of the module: the gate must hold every card at the busy clock, so this column must equal C |
| D | `insmod`, keeper running | the delivered saving: the clock lowered on the keeper's answer alone |
| B | `insmod`, `<bdf> force` rewritten every second | the floor: the same clock reached without the keeper, as the cross-check that D is a saving and not a nicer measurement of the same thing |

Settle each column for about 45 s, then sample at 1 Hz for two minutes. No column is valid with a
compute client attached: `nvidia-smi --query-compute-apps=pid` must print nothing first. The meter
belongs to the board and includes whatever else the slot draws, so only the difference between
columns is attributable to this feature.

### What it delivers

About a third of what an idle card draws, on each governed card. `A` equals `C`, so the module costs
nothing by being resident, and `D` equals `B`, so the policy reaches the floor the hardware offers
rather than a point of its own choosing. The same saving is there on a card whose serving engine is
resident and at rest, which is why the keeper answers for a resident card instead of standing aside:
a card that is loaded is not a card that cannot be slowed.

What a loaded card does give up is the memory it is holding. A card that has been handed most of its
memory costs a few watts at the idle clock to keep it, and freezing every process that owns that
memory changes nothing, so those watts are the price of an allocation rather than of a workload and
no policy takes them back.

The same two states can be reached by pinning rather than by policy, which is the cross-check that
depends on nothing else on the machine. Pinned idle needs a `force` lease, which is the operator
saying the card is empty:

```bash
echo '0000:06:00.0 force' | sudo tee /sys/kernel/cmp_hbm_pm/lease   # say the pin is meant
echo 2 | sudo tee /sys/module/cmp_hbm_pm/parameters/mode             # the floor
sleep 5                                                              # read the meter
echo 1 | sudo tee /sys/module/cmp_hbm_pm/parameters/mode             # the baseline
sleep 5                                                              # read the meter
echo 0 | sudo tee /sys/module/cmp_hbm_pm/parameters/mode             # the policy
sleep 15                                                             # read the meter again
```

Both directions of the wake path belong with every column. Kill the keeper, or stop refreshing a
`force`, and the card must be back on its busy clock within `lease_ms` plus one poll, with the
transition logged as `because idle lease stale`; a card that comes down and stays down is a broken
feature that looks like a working one until somebody sends it a request. Under load the same two
files are the check: with requests in flight the card must read `lease … busy` with the keeper's
client count in its note and `switches` must not move, and between requests on a card somebody
owns the counters go silent — `active 0x0`, `quiet` climbing — without the card switching.
`verify.sh` prints the status file and reports a non-zero `errors` or a halted card.

### What the counter floor is bounded by

The keeper is the busiest thing on a card that is doing nothing: three NVML calls a round is three
RPCs into the firmware, and they move the same counters the governor watches. A floor below that
movement makes the daemon's own polling the wake source, and a card with an engine on it then wakes
on a schedule instead of on demand. A floor above what the smallest real request produces is worse,
because it is a floor that lets a health check be served at the idle clock forever, and a health
check is exactly the small request a load balancer repeats. `resident_wake_events` is set between
those two movements, which is why it is a threshold on one sample rather than a running total: a
running total turns the floor into a delay, and a delay is a wake with a different name. What still
sees a workload too small for the floor is shape rather than count -- a counter moving in every one
of four consecutive samples is work at any size, and the keeper's polling moves one sample at a time.

The ceiling is the other half of the same argument. A floor high enough to sit above everything is
not a loose policy, it is the counters' veto switched off by a policy write, so the module refuses
writes at and above `1<<20` rather than accepting a number that would silently disable the safety net.
The floor in force is printed in the status header, so the rule a card is being judged against can be
read without rerunning anything.

A stay that saved nothing is a separate failure, and it is a visible one: the card line prints
`flaps N`. The guard asks two questions of a stay -- shorter than the quiet period that earned it, or,
when the wake was housekeeping rather than work, shorter than the interval the card spent up -- because
a card that is up more than it is down is not idle however each individual stay looked. A wake whose
own sample is a large multiple of the floor is exempt from the second question: a card that served a
request and came back down is the feature working, and the only thing a pause could delay is its next
watt. Where the floor is `0` there is nothing to compare against and the second question stays off.

### What a mistaken decision costs

The counters are a veto and not a vote, and both halves of that are properties of the hardware rather
than of this implementation. They report the onset of work dependably: the first sample after a
request carries the request, and the module has the card back at its busy clock within one poll. They
cannot be trusted with its continuation: a sample can stall for seconds while a card is saturated, and
a silent counter is not evidence of an idle card. So a card wrongly put to sleep between two requests
is raised by the next one, and a card wrongly thought idle in the middle of sustained work is caught
by the keeper's utilisation and power floors. Neither reading covers the other, and neither one alone
is the safety net.

Utilisation is the discriminator between the two states, and the only one: it separates a serving card
from an idle one on every card tried, while the client list does not move between them at all, and
power separates nothing at the levels an idle-at-rest card and a serving card actually draw. That is
why the shipped rule reads utilisation and reports clients rather than trusting either of the other
two. It is also why the power floor sits above both readings: it is a backstop against a card drawing
real power while reporting no utilisation, not the thing keeping a serving card busy, and no single
threshold there separates a card at rest from a card whose neighbour is streaming through its memory.

The framebuffer is not what a wrong decision puts at risk. The stop is asserted and released inside one
transition, so a card at the idle clock has its framebuffer request path running normally, and
`fb-stopped` is a flag set for microseconds in the middle of a switch. A card wrongly called idle is a
card with slow memory and not a card with no memory, and slow memory has a price rather than a hazard:
a whole request served at the idle clock takes about twice as long and comes back correct, with no
uncorrected ECC and nothing in the engine's log. Byte-comparing answers against a baseline is not a
corruption check on a generative engine -- two identical requests do not produce identical text, so
that test fails everything and passes nothing; uncorrectable ECC, pending row remap and the engine's
own log are the checks that mean something.

A transition costs the request that triggers it the register sequence, a couple of milliseconds, which
is inside the spread the same request shows when the card never slept. Sleeping is therefore not a tax
on every request, only on the one that finds the card down.

### What is still assumed

The evidence behind the relaxed rule is one container at a time, one serving engine, one request shape.
A box whose cards serve unrelated work loses the idle card's watts to the peer veto. A workload that
moves the borrowed counters by less than the floor in every sample rather than once a round is the one
shape the counters cannot see, and it would be left at the idle clock until utilisation or the power
floor noticed it -- which is the twice-as-long case rather than a failure.

## How it fails

The failure modes all point the same way: the card keeps its busy clock, and in one case it stops
being usable until somebody intervenes.

- **A refusal is the common answer, not an anomaly.** Every reason in the table above means the
  card stays at the clock it booted with; `declines` grows and nothing else happens. Each distinct
  reason is printed once per card and not again while the card stays on reasons already said, so a
  card that is being used does not spend the machine's log on one unchanging sentence and a card
  that has started failing for a *new* reason is not hidden by the one it is failing for. How often
  a reason is being answered is `declines`, and the reason in force is the last field of the card's
  status line.
- **A refused or absent lease is terminal for the idle decision.** The governor re-asks every poll
  while a card sits at the idle clock, so a keeper that dies wakes the card instead of leaving it
  down. Counters can wake it too, and the two readings disagree in the direction that matters: the
  counters have gone silent for seconds on a card drawing full board power, and they have moved on a
  card whose client list NVML still reported empty because the framework had not registered a context
  yet. That asymmetry is the argument for a veto rather than a vote: the counters answer at the moments
  where answering wrong would cost the most, and nowhere else.
- **A failed transition backs off in both directions.** Waits double up to 5 s and reset when the
  card is seen working. The PLL and refresh state are read before `fb_stop()`, so a card whose clock
  cannot be named is refused without its framebuffer being touched. After a failure the clock is
  read back: busy ends the wake, idle keeps the card marked for another attempt, and an unreadable
  clock keeps the saved profile and retries after the backoff. A wake failure has its own backoff,
  separate from the pause a successful release arms. The one loop that retries a release, rather
  than a transition, asks six times and then stops.
- **A transition started under traffic that is already running is the one that costs a client.** Every
  switch takes the framebuffer away, the wake included, and the stop's ACK says only that the memory
  controllers may be stopped -- not that the client on the card has stopped submitting. A request that
  arrives inside that window has no memory to read until the release, which is why the wake asks the
  busy question before it starts and why `live_clock` exists. Each switch prints its phases separately,
  so an outlier names the phase that spent the time rather than reporting a duration; in a slow switch
  the handshake is not where the time goes, it is the clock phase and the wait for the card to come back
  -- including the reads that exist only to flush a posted write, which is why that loop carries a
  deadline. An unbounded loop records a card that has stopped answering as a slow one.
- **The window the framebuffer is held away is a budget, not a list of waits.** Every wait inside it has
  its own bound -- a millisecond of spinning for the stop ACK, 20 ms for a PLL lock -- and separate
  bounds are what make a transition that never finished possible to miss, because none of them is
  individually the thing that was waiting. `CMP_HBM_FBAWAY_US` is armed at the stop and cleared the moment
  the release is asked for, and every loop in between takes the shorter of itself and it. The budget is
  set so a healthy switch fits inside it with a wide margin and a card that has stopped answering is cut
  off long before the client would report the stall: spending it produces a refused transition that hands
  the framebuffer back at once, rather than a card whose memory this module cannot reach while something is
  trying to use it. The release keeps its patience on purpose -- the clear is written before the budget is
  cleared, so what stops is the holding and not the asking -- but it keeps few rounds of it, because a
  release that has not landed almost immediately is a release that has stopped being answered, and the
  rounds are time the client is locked out.
- **Before the stop, the card is asked whether it is there.** Eight reads of the PLL status register have
  to come back inside 250 µs (`CMP_HBM_PROBE_READS`, `CMP_HBM_PROBE_US`) or the transition is refused
  without the framebuffer being touched. This is the only place in the sequence where a no is free, so it
  is where slowness is judged: after `fb_stop()` a refusal costs the client the window as well as the
  transition. It is a probe and not a gate -- it says nothing about whether the PLL will lock -- and the
  wake believes it eight times, after which the wake goes ahead, because a guard that could pin a busy
  card to the low clock forever is a second failure of the same shape.
- **The wake direction asks the busy question too.** The second look at the borrowed counters used to run
  only before lowering the clock, which is backwards: the idle direction is entered from a card the samples
  have called quiet for a whole second, while the wake is the only transition that is ever started under
  load. A wake now steps back if firmware has re-armed a counter across the stop, or if the counters have
  moved since the sample that asked for the clock. Stepping back costs the client one stop-and-release and
  leaves it on a clock it runs on correctly, so it is counted and capped at eight, and a switch that
  completes re-arms the count. A step back is retried on the next poll rather than on the wake's backoff:
  the thing being waited for is a gap between two kernels, which either turns up inside a few poll
  intervals or does not turn up, and holding a working client at a fraction of its memory clock for
  seconds to protect it from a window of milliseconds is the same mistake with the sign changed.
- **A card that will not stay down stops being asked.** Being woken by the counters is the correct
  answer; being woken before the card has stayed down as long as the quiet period that put it there
  means the card was never idle, and asking it again a second later buys the register sequence and
  no watts. A resident framework's housekeeping produces exactly that shape on a card with nothing
  running on it. The next attempt is now deferred by `idle_ms` doubled for each consecutive short stay,
  capped at 30 s, and the count prints on the card line as `flaps N`. Nothing about a real request is
  delayed by this: the counters still veto the moment they cross `wake_events`, and the pause stands only
  between two attempts to *lower* the clock.
- **A framebuffer that cannot be resumed takes the card out of the governor and leaves the
  release owed.** The first failed release latches the halt: one `KERN_EMERG` line with the two
  handshake registers, no more samples, no more clock moves. It is not the end of the transition,
  because a halt that keeps the stop asserted leaves GSP-RM without a route to its own memory, and
  a card in that state is a card nobody can use. So the halted card is still visited, by a loop
  that does one thing: `fb_start()` again at 1 s, 2 s, 5 s, 10 s, 30 s and 30 s, each attempt
  re-asserting the clear and each one counted in `errors`. Either the card gives its framebuffer
  back and returns to governance with its profile re-read, or the module gives up in a
  `KERN_EMERG` line that names a GPU reset. Each of those attempts waits with the same graded
  patience the stop does -- a millisecond of spinning, then about twenty milliseconds of
  sleeping -- because the request word is shared with firmware and says only that the stop has not
  dropped yet. What patience cannot remove is the ambiguity: a request word still set reads the same
  whether firmware holds its own stop and will drop it or the card's firmware is wedged and never
  will, and only the first of those is recoverable from the host. A reset performed after the give-up
  returns the card to the driver and leaves the halt in place, so it costs the saving and not the GPU.
  Retrying every `poll_ms` instead of on this ladder turns a halted card into a wall of `errors`; the
  latch is what bounds it now, at six attempts and then a finished loop.
- **The interface never hangs a reader.** `status` and `perf_table` print `status unavailable` /
  `perf table unavailable` rather than blocking, and the lease writer takes `-EBUSY` and retries.
  An unreadable status line means the worker list is held, which is a thing to know rather than a
  thing to wait for.
- **Readers may hold the card's lock, so they are bounded too.** `perf_table` reads a megabyte of PROM
  in a worker with `usleep_range` between chunks, during which `status` may answer `status unavailable`;
  `switches`, `declines` and `errors` do not move across it.

Nothing in the module reaches RM: it writes registers and reads registers. On a driver built
without `CMPEnableHbmPm=1` it reads one masked word, prints `refresh access closed` once per card,
prints 0 for both frequencies, and does not touch anything; the card is left on the clock a machine
without this feature is on anyway.

## What it does not do

It does not touch the engine clock, the voltage, or the perf table.

### Why this does not also add a P8

`gpu-unlock 3.0.0-beta` ([Zagitta/gpu-unlock](https://github.com/Zagitta/gpu-unlock/tree/3.0.0-beta))
also adds an idle performance level to the VBIOS' perf table: `gpu_unlock_vbios_p8_overrides()`
copies the P0 row, calls the copy P8, and lowers the floor of five domains — GPC, XBAR, SYS, NVD
and HOST, indexes 0, 1, 3, 5 and 9 — to 135 MHz. The two halves are easy to confuse from a
distance, and this section exists to stop that: what follows is the answer this bench produced,
with the measurement that produced each part of it, because "we did not try it" and "we tried it
and the card says it cannot work" are different answers and only one of them closes a line of
work.

The card reports `P0` whether it is serving, idle, or pinned to the idle clock, so nothing
coming out of `nvidia-smi` can say whether a lower level exists on this board at all. The table
can, and it is read from the card rather than inferred: see
[What the card's performance table says](#what-the-cards-performance-table-says). Three things
came back, and each one on its own is enough to stop.

**One, this image is in the one shape upstream's generator declines.** It writes its row into the
first slot of the table and nowhere else — `empty != offset + 10` returns `-EOPNOTSUPP`, on the
ground that "RM's idle limit uses insertion level zero, so do not put P8 after an existing state
or reorder the factory entries". This card's P0 *is* the first row and its three free rows follow
it, so the insertion point does not exist. The decoder prints that verdict as the `-95` line
above, and it is worth saying what it did *not* refuse over: every other precondition upstream
checks is satisfied here — format `0x60`, header 10, five domains, stride 6, rows of 65, exactly
one P0, and P0's first five bytes are `0f 08 03 00 00`, one of the two byte patterns upstream
accepts. So the refusal is positional, not a layout this decoder misread, and the card's table is
not secretly in some unsupported form: it is in the supported form with the free rows in the wrong
order for an edit that only writes row zero.

**Two, a P8 that could be inserted would not move the memory clock, which is the only clock this
feature is about.** Upstream copies the P0 row and lowers those five domains, and its own comment
says the rest stays: "Voltage policy and the HBM tuple stay intact; the original P0 row is never
edited". The HBM tuple on this card is domain 2 of the P0 row, at a floor of 1728 MHz, which is
the number RM offers as the card's only memory clock and the number the governor reads off the PLL
— so the table, the register and NVML agree, and a P8 built by copying this row keeps the memory
where it is and asks five *core and fabric* domains to come down instead. One of those five is
settled by the table itself: GPC's floor is already 210, and the lowest of the hundred graphics points NVML lists for this card is 210, so a floor of
135 has no selectable clock beneath it — which is what `nvidia-smi -lgc 135,135` demonstrated by
accepting the request, holding the graphics clock at 210, and moving the meter by nothing worth
the name. Nor can the row itself carry a voltage:
all 65 bytes of it are accounted for by the level id, the four policy bytes and ten six-byte
domain tuples, and upstream's phrase for what copying the row copies is "the tested P0 power/link
policies" — a policy, not a number of volts. Upstream's own map of the same data image says where
the rest of it lives: it reads the perf table at pointer 0 and goes elsewhere for everything else,
to 8 for the clock table, 12 for the clock programs and 0x2c for a power-policy table of its own
(format `0x30`, TGP in milliwatts). What a copied row does not reach, the mechanism does not reach.

**Three, what is left of the idea cannot be delivered on the driver this repository supports.**
The override is published to RM through `NVreg_RegistryBinaryFilePerDevice`, which the 610 branch
does not have; it appears in the open kernel driver at 615.78.08. So the price is changing the
driver version every installation is pinned to, *and* writing a row into a table RM owns, in order
to find out whether RM would ever select it.

**What none of this measured** is the one lever still theoretically live: whether XBAR (615), SYS
(630), NVD (585) and HOST (555) would come down to 135 and take watts with them, if a row existed
that RM would select. That is untested, and nothing can test it without hand-forging
a row into a firmware-owned table, which is the point where a driver patch becomes a reflashing
risk on a card whose recovery procedure is in this repository because it can go wrong. Against
that unknown stands the saving this module already delivers, on the same cards, without a row.
Anyone
who does forge a row has the decode above as a starting point and
`/sys/kernel/cmp_hbm_pm/perf_table` as the way to check whether it landed where they meant and
carries the floors they wrote.

Nothing here changes what the card reports about its memory, and nothing here calls into RM.

## What has been checked

The register sequence is the one `gpu-unlock 3.0.0-beta`
([Zagitta/gpu-unlock](https://github.com/Zagitta/gpu-unlock/tree/3.0.0-beta)) runs; the
counter-borrowing, the fence and the bypass are all there because that implementation found the other
versions of those failed, and the ROM walk the perf-table file uses is copied rather than
reconstructed. The rollback policy that kept traffic stopped when the way back failed is the one part
deliberately not upstream's: it could hold a card's framebuffer out of service for minutes at a
stretch, and the halt described above is what replaces it.

Two kinds of guarantee are checked here, and they are not the same kind. What the tests check is the
shape of the safety, with no card in the loop: that no path reaches the stop request without a lease,
that every way the lease can fail lands on `busy`, that the veto is absolute and has no subset to
configure, that a halted card is never governed again and that its poll stops rescheduling once the
release it owes is spent, that the release itself is bounded by an attempt count and a wall-clock
deadline rather than by a rate limiter, that failures back off, that the keeper's own unknowns are
refusals, that the module builds against the kernels CI has headers for and the kernel the cards run,
that every symbol it asks for exists there, that the two masks it writes through are the two the patch
opens, and that the installer and uninstaller agree about its name.

What hardware checks is that the sequence and the policy survive contact with a card: both directions
of the switch, metered as they were produced; the column in which the governor is resident with no
keeper answering, which has to look like the column with no governor at all; durability across
hundreds of transitions with a serving framework resident, with `errors`, the halt flag, Xid and
uncorrected ECC all unmoved; a serving card refusing to sleep, and a card with a client on it refusing
to sleep on the keeper's answer alone even when its counters have gone quiet; a card waking the moment
a context attaches to it while its neighbour stays down; the boot path, where the module is not loaded
yet and the keeper exits for systemd to retry; and the installer, the unit and `verify.sh` answering the
failure each exists for rather than reporting a machine with nothing idle on it.

The halt has been seen on hardware rather than reasoned about: a release that does not take, the card's
own firmware stopping answering its RPCs about a minute later, and the card coming back only for a GPU
reset. That is what the release timeout, the ladder and the two kinds of `halted` are sized against.

## What has not been checked yet

Three things are open. None of them is a reason to leave a card alone today; each is a reason not to say
more about a card than the evidence supports.

**A transition issued while a request is in flight** is survivable on the two states that can be reached
by hand: a whole request served at the idle clock, and a card held at the busy clock while a request
runs on it. The stage that cannot be reached by sending an ordinary request is a real transition issued
under one, and the reason it cannot be reached is the counter veto, which reads the borrowed counters
immediately before it asks the hardware and is refused by any live request first. Reaching it means
making the counters blind deliberately, at the ceiling the module allows, on a container that can be
restarted and with a request somebody is willing to lose. `live_clock` is the path that removes the
reason for asking.

**The halt latch** has been seen from one side only: a card that never recovered. What is unmeasured is
how long a release that is going to succeed takes once it has failed once. Until that is known the rungs
are sized by what a wedged card costs rather than by what a recovering one needs, and the cost of sizing
them wrong is bounded -- a card left on its busy clock if a reset is done first, one minute of halted
card if the release comes back.

**The flap guard's newer half** -- a stay shorter than the interval the card spent up -- has been made to
fire on a bench and never on a configuration anyone would ship. It is the half that decides whether a
short `idle_ms` is a setting or a trap, and it is the kind of arithmetic a text match in a test file
passes while the comparison is the wrong way round.

The resident rule is likewise one engine and one request shape at a time. A box whose cards serve
unrelated work loses the idle card's watts to the peer veto, which is the safe direction and the
expensive one. And the counter floor is coupled to the keeper's own polling rate, because that polling is
the noise the floor has to clear; the coupling lives in the constants rather than being derived, so a
machine that doubles the poll rate without doubling the floor is a machine that will wobble again.
