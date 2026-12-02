"""Live Check recognition engine: the plain-logic parts (plan 21 WP-B, plan 21b section 7).

Nothing here loads a model, reads a picture file, touches a database or the network. These
modules are written as plain, testable Python so the same rules (and the same test cases) can be
used by the offline scorer, the Live Check service and the phone clients:

    decide.py       the decision rules of 21b 7.2 (EXACT / ARTWORK / UNSURE / NO_CARD /
                    NOT_IN_CATALOGUE), including the two-looks rule
    textmatch.py    card numbers and names read by the device (21b 7.4)
    slab_label.py   reading a slab label and what graded price may be shown (21b 7.5)
    lot_tracker.py  which card is "the lot" and when to send it (21b 7.3)
    verdict.py      the panel's over/under maths (21b 10.4), with verdict_cases.json shared
                    with the web, iPhone and Android clients

The picture side (finder.py, library.py, recognise.py, run_bench.py) needs numpy, OpenCV and
onnxruntime and is imported only by the service and the benchmark runner, never by the rule modules.

The thresholds in decide.py have no defaults on purpose: they must come from the tuning split
of the WP-A benchmark (plan 21b 7.2) and be recorded in plan 21's Log.
"""
