#!/usr/bin/env python3
"""
Check that every guard atom gtpyhop-diagnostics extracts is a real precondition.

    python tools/diagnostics_guard_check.py

Why this exists. explain_dead_end names as blockers the atoms that evaluate
false against the failing state. That is only honest if every atom is
*necessary*: implied by the requirement it was lifted from, so that its
failing really does block the action. 0.1.0 broke this for a guard-and-bail
on a conjunction. `if A and B: return False` requires only `not (A and B)`,
but the extractor split the test on `and` and negated each part, reporting
`not A` and `not B` as two separate requirements. With A true, B false and
some other guard failing, A was named as a blocker although it blocked
nothing. It was found by a consumer, measuring the package on 436 generated
domains, as false atoms on actions that had in fact been applied.

The first case below is the generic invariant that catches this class
without anyone anticipating the particular shape: for generated guard
expressions in every guard form, the conjunction of the extracted atoms must
be *equivalent* to the requirement, checked by truth table. Equivalence is
two properties at once -- each atom is implied by the requirement (it is
sound), and together they imply it (none was lost). The rest pin the
documented idioms, the reported reproduction end to end, and the bundled
actions the fix changed.

Splitting a test into atoms has a second cost, which the truth table cannot
see because its leaves never raise: each atom is evaluated on its own, so one
that the test's short-circuit protects can raise although Python never
evaluated it. `if not hasattr(state, 'fuel') or state.fuel[x] <= 0: return
False`, with no `fuel`, rightly blames the hasattr, but evaluating the second
atom raises AttributeError, and reporting that as unevaluated made a clean
diagnosis look inconclusive. Such an atom is now reported as not reached. The
partial-leaf case is the generic invariant for it: with leaves that can
raise, in every state where the real test evaluates without raising, no atom
is left unevaluated, and the blocking set is what evaluating each atom alone
gives, non-empty exactly when the requirement fails; in every state, raising
or not, no atom Python did evaluate is reported as not reached. Two concrete cases follow: the fuel shape
end to end through the planner, and the bundled netrunner guard it was found
next to.

A bail on `A or B` makes negated atoms routine, and a negated atom's source
states the opposite of what the action requires: in `if not state.ok[x] or
state.locked[x]: return False`, the requirement on the second atom is
`not (state.locked[x])`. Printing the bare source with held=True read as
"locked is True" when it was False. The lock case pins that every rendering
-- an AtomResult's repr and the summary's blocking and not-reached lists --
shows the requirement, and the fuel case checks its not-reached atom the same
way.
"""

import ast
import io
import itertools
import os
import random
import re
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for pkg in ('gtpyhop-core', 'gtpyhop-diagnostics'):
    sys.path.insert(0, os.path.join(REPO, 'packages', pkg, 'src'))

_stdout = sys.stdout
sys.stdout = io.StringIO()
import gtpyhop                                                    # noqa: E402
from gtpyhop.diagnostics import (explain_dead_end,                 # noqa: E402
                                 extract_action_guards, load_guards)
from gtpyhop.diagnostics.explain import _evaluate_atoms           # noqa: E402
sys.stdout = _stdout

EXAMPLES = os.path.join(REPO, 'packages', 'gtpyhop-examples', 'src', 'gtpyhop', 'examples')

CASES = []


def case(name):
    def register(fn):
        CASES.append((name, fn))
        return fn
    return register


def quiet(fn, *args, **kwargs):
    """Call fn with stdout suppressed; the planner is chatty."""
    out = sys.stdout
    sys.stdout = io.StringIO()
    try:
        return fn(*args, **kwargs)
    finally:
        sys.stdout = out


def atoms_of(src):
    func = ast.parse(src).body[0]
    return [(a.source, a.negated) for a in extract_action_guards(func, src).atoms]


# --- the generic invariant -------------------------------------------------

LEAVES = ['state.p[x]', 'state.q[x]', 'state.r[x]', 'state.s[x]']

# Every shape the extractor recognises, with whether its requirement is the
# test (False) or the negation of the test (True).
FORMS = [
    ('bail on return False', True,
     "def a(state, x):\n    if {T}:\n        return False\n    state.done[x] = 1\n    return state\n"),
    ('bail on bare return', True,
     "def a(state, x):\n    if {T}:\n        return\n    state.done[x] = 1\n    return state\n"),
    ('wrapping guard', False,
     "def a(state, x):\n    if {T}:\n        state.done[x] = 1\n        return state\n"),
    ('else that bails', False,
     "def a(state, x):\n    if {T}:\n        state.done[x] = 1\n    else:\n        return False\n"
     "    return state\n"),
]


def generate(rng, depth):
    if depth == 0 or rng.random() < 0.3:
        return rng.choice(LEAVES)
    roll = rng.random()
    if roll < 0.25:
        return 'not ' + parenthesise(generate(rng, depth - 1))
    op = ' and ' if roll < 0.62 else ' or '
    return op.join(parenthesise(generate(rng, depth - 1)) for _ in range(rng.choice([2, 2, 3])))


def parenthesise(expr):
    return expr if expr in LEAVES else '(' + expr + ')'


class _S(object):
    pass


def assignments():
    for bits in itertools.product([False, True], repeat=len(LEAVES)):
        state = _S()
        state.p, state.q, state.r, state.s = ({'x': b} for b in bits)
        yield {'state': state, 'x': 'x'}


def truth(node, env):
    return bool(eval(compile(ast.Expression(body=node), '<guard>', 'eval'), env))  # noqa: S307


@case('atoms are exactly the requirement, by truth table (the general invariant)')
def _():
    rng = random.Random(20261116)
    envs = list(assignments())
    expressions, checked, atoms_seen = set(), 0, 0
    while len(expressions) < 400:
        expressions.add(generate(rng, rng.choice([1, 2, 3])))
    for test_src in sorted(expressions):
        for form, negated_req, template in FORMS:
            src = template.format(T=test_src)
            func = ast.parse(src).body[0]
            test = func.body[0].test
            atoms = extract_action_guards(func, src).atoms
            atoms_seen += len(atoms)
            for env in envs:
                required = truth(test, env) != negated_req
                held = [truth(a.node, env) != a.negated for a in atoms]
                if required and not all(held):
                    bad = [a for a, h in zip(atoms, held) if not h]
                    return False, ("{}: `{}` holds, yet atom {} is reported false -- it is "
                                   "not a precondition".format(form, test_src, bad[0]))
                if all(held) and not required:
                    return False, ("{}: `{}` fails, yet every atom holds -- a precondition "
                                   "was lost".format(form, test_src))
            checked += 1
    return True, "{} guards, {} atoms, {} assignments each".format(checked, atoms_seen, len(envs))


# --- the same, with leaves that can raise ------------------------------------

class _Raises(object):
    def __repr__(self):
        return 'RAISES'


RAISES = _Raises()


class _Leaf(object):
    """A state variable whose every lookup is logged, and may raise."""

    def __init__(self, value, log):
        self.value, self.log = value, log

    def __getitem__(self, tag):
        self.log.append(tag)
        if self.value is RAISES:
            raise KeyError(tag)
        return self.value


def tag_leaves(test_src):
    """Give every leaf occurrence its own key, so a lookup names the occurrence."""
    count = itertools.count()
    return re.sub(r'state\.([pqrs])\[x\]',
                  lambda m: 'state.{}[{}]'.format(m.group(1), next(count)), test_src)


def first_leaf(node):
    """The leaf Python evaluates first whenever it evaluates `node` at all."""
    while not isinstance(node, ast.Subscript):
        node = node.operand if isinstance(node, ast.UnaryOp) else node.values[0]
    key = getattr(node.slice, 'value', node.slice)    # 3.8 wraps it in ast.Index
    return key.value if isinstance(key, ast.Constant) else key


def evaluate_alone(atom, state):
    try:
        return truth(atom.node, {'state': state}) != atom.negated
    except KeyError:
        return None


@case('with partial leaves, only atoms Python reached can be unevaluated (short-circuit)')
def _():
    rng = random.Random(20261130)
    expressions = set()
    while len(expressions) < 400:
        expressions.add(tag_leaves(generate(rng, rng.choice([1, 2, 3]))))
    checked = clean = skipped_seen = 0
    for test_src in sorted(expressions):
        for form, negated_req, template in FORMS:
            src = template.format(T=test_src)
            func = ast.parse(src).body[0]
            test = func.body[0].test
            atoms = extract_action_guards(func, src).atoms
            for values in itertools.product([False, True, RAISES], repeat=len(LEAVES)):
                log = []
                state = _S()
                state.p, state.q, state.r, state.s = (_Leaf(v, log) for v in values)
                try:
                    required = truth(test, {'state': state}) != negated_req
                except KeyError:
                    required = None   # the action itself would have raised
                reached = set(log)
                results = _evaluate_atoms(atoms, 'state', state, {}, {})
                for atom, result in zip(atoms, results):
                    python_reached = first_leaf(atom.node) in reached
                    if result.skipped_by is not None and python_reached:
                        return False, ("{}: `{}` with {}: {} reported not reached, yet Python "
                                       "evaluated it".format(form, test_src, values, atom))
                    if result.held is not evaluate_alone(atom, state) \
                            and result.skipped_by is None:
                        return False, ("{}: `{}` with {}: {} held={}, alone it differs"
                                       .format(form, test_src, values, atom, result.held))
                    if result.held is None and result.skipped_by is None \
                            and required is not None:
                        return False, ("{}: `{}` with {}: {} reported unevaluated, yet the "
                                       "test evaluated cleanly".format(form, test_src, values, atom))
                    skipped_seen += result.skipped_by is not None
                if required is None:
                    continue          # the raising atom was reached: it stays unevaluated
                clean += 1
                blocking = [r for r in results if r.held is False]
                if bool(blocking) == required:
                    return False, ("{}: `{}` with {}: requirement {}, blocking {}"
                                   .format(form, test_src, values, required, blocking))
            checked += 1
    return True, ("{} guards, {} cleanly-evaluating states, {} atoms not reached"
                  .format(checked, clean, skipped_seen))


# --- the documented idioms --------------------------------------------------

@case('a bail on `A and B` is one atom, not two negations')
def _():
    got = atoms_of("def a(s, x):\n    if s.p[x] and s.q[x]:\n        return False\n    return s\n")
    want = [('s.p[x] and s.q[x]', True)]
    return got == want, got


@case('`if not (A and B): return False` still names A and B separately')
def _():
    got = atoms_of("def a(s, x):\n    if not (s.p[x] and s.q[x]):\n        return False\n    return s\n")
    want = [('s.p[x]', False), ('s.q[x]', False)]
    return got == want, got


@case('a wrapping guard still splits on `and` and keeps `or` whole')
def _():
    got = atoms_of("def a(s, x):\n    if s.p[x] and (s.q[x] or s.r[x]):\n        return s\n")
    want = [('s.p[x]', False), ('s.q[x] or s.r[x]', False)]
    return got == want, got


@case('a bail on `A or B` names each side: it requires `not A and not B`')
def _():
    got = atoms_of("def a(s, x):\n    if s.p[x] < 4 or s.p[x] > 95:\n        return False\n    return s\n")
    want = [('s.p[x] < 4', True), ('s.p[x] > 95', True)]
    return got == want, got


@case('a wrapping `not (A or B)` splits the same way; a lone `not X` stays as written')
def _():
    got = atoms_of("def a(s, x):\n    if not (s.p[x] or s.q[x]) and not s.r[x]:\n        return s\n")
    want = [('s.p[x]', True), ('s.q[x]', True), ('not s.r[x]', False)]
    return got == want, got


# --- the reported reproduction, end to end -----------------------------------

REPRO = '''
import gtpyhop
domain = gtpyhop.Domain('guard_check_repro')

def a_go(state, x):
    if state.locked_a[x] and state.locked_b[x]:   # bail only when BOTH are locked
        return False
    if not state.fuel[x] > 0:
        return False
    state.at[x] = 'there'
    return state

gtpyhop.declare_actions(a_go)
'''


def plan_and_explain(domain_src, state, task):
    """Plan `task` in the domain `domain_src` defines, and explain the dead end."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'domain.py')
        with open(path, 'w') as handle:
            handle.write(domain_src)
        namespace = {}
        quiet(exec, compile(domain_src, path, 'exec'), namespace)
        with quiet(gtpyhop.PlannerSession, domain=namespace['domain'], verbose=0) as session:
            result = quiet(session.find_plan, state, [task], trace=True, trace_state=True)
        return explain_dead_end(result.trace, path)


@case('reported reproduction: only the fuel guard is named')
def _():
    state = gtpyhop.State('s')
    state.locked_a, state.locked_b = {'x': True}, {'x': False}
    state.fuel, state.at = {'x': 0}, {'x': 'here'}
    report = plan_and_explain(REPRO, state, ('a_go', 'x'))
    want = "a_go('x') was blocked by: state.fuel[x] > 0"
    return report.summary() == want, report.summary()


# --- a short-circuit-protected atom, end to end -----------------------------

FUEL = '''
import gtpyhop
domain = gtpyhop.Domain('guard_check_fuel')

def a_drive(state, x):
    if not hasattr(state, 'fuel') or state.fuel[x] <= 0:
        return False
    state.at[x] = 'there'
    return state

gtpyhop.declare_actions(a_drive)
'''


@case('`not hasattr(s, X) or s.X[k] <= 0` bail: hasattr blocks, the rest is not reached')
def _():
    state = gtpyhop.State('s')               # no `fuel` at all
    state.at = {'x': 'here'}
    report = plan_and_explain(FUEL, state, ('a_drive', 'x'))
    got = ([r.requirement for r in report.blocking], [r.requirement for r in report.not_reached],
           [r.requirement for r in report.unevaluated], report.note, report.summary())
    want = (["hasattr(state, 'fuel')"], ['not (state.fuel[x] <= 0)'], [], None,
            "a_drive('x') was blocked by: hasattr(state, 'fuel') "
            "-- not reached: not (state.fuel[x] <= 0)")
    return got == want, got


@case('bundled android_netrunner `current_run is None or current_run.get(...)` bail')
def _():
    table = load_guards(os.path.join(EXAMPLES, 'android_netrunner', 'domain.py'))
    guards = table['m_handle_encounter']
    atoms = [a for a in guards.atoms if 'current_run' in a.source]
    if [a.source for a in atoms] != ['state.current_run is None',
                                    "state.current_run.get('run_ended')"] \
            or len(set(a.if_id for a in atoms)) != 1:
        return False, atoms
    state = gtpyhop.State('s')
    state.current_run = None
    results = _evaluate_atoms(atoms, guards.state_param, state, {}, {})
    got = [(r.source, r.held, r.skipped_by is not None) for r in results]
    want = [('state.current_run is None', False, False),
            ("state.current_run.get('run_ended')", None, True)]
    return got == want, got


# --- a negated atom is shown as the requirement it is ------------------------

LOCK = '''
import gtpyhop
domain = gtpyhop.Domain('guard_check_lock')

def a_open(state, x):
    if not state.ok[x] or state.locked[x]:
        return False
    state.open[x] = True
    return state

gtpyhop.declare_actions(a_open)
'''


@case('a negated atom reads as `not (...)`, never as its bare source')
def _():
    got = []
    for ok, locked in ((False, False), (True, True)):
        state = gtpyhop.State('s')
        state.ok, state.locked, state.open = {'x': ok}, {'x': locked}, {'x': False}
        report = plan_and_explain(LOCK, state, ('a_open', 'x'))
        got.append(([repr(r) for r in report.candidates], report.summary()))
    want = [(["AtomResult('state.ok[x]', held=False)",
              "AtomResult('not (state.locked[x])', held=True)"],
             "a_open('x') was blocked by: state.ok[x]"),
            (["AtomResult('state.ok[x]', held=True)",
              "AtomResult('not (state.locked[x])', held=False)"],
             "a_open('x') was blocked by: not (state.locked[x])")]
    return got == want, got


# --- the bundled actions the fix changed --------------------------------------

@case('bundled cross_server a_open_gripper: its `hasattr and ==` bail stays whole')
def _():
    table = load_guards(os.path.join(EXAMPLES, 'mcp-orchestration', 'cross_server'))
    got = [(a.source, a.negated) for a in table['a_open_gripper'].atoms]
    want = ('hasattr(state, \'gripper_state\') and state.gripper_state == "open"', True)
    if want not in got:
        return False, got
    split = [s for s, n in got if n and s in ("hasattr(state, 'gripper_state')",
                                              'state.gripper_state == "open"')]
    return not split, got


def main():
    print("diagnostics guard check\n")
    failed = 0
    for name, fn in CASES:
        try:
            ok, detail = fn()
        except Exception as exc:                                  # noqa: BLE001
            ok, detail = False, "raised {!r}".format(exc)
        print("  {}  {}".format('PASS' if ok else 'FAIL', name))
        if not ok:
            failed += 1
            print("        {}".format(detail))
    print("\n{}/{} passed".format(len(CASES) - failed, len(CASES)))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
