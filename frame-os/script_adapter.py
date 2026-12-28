"""Script adapters turn structured facts into six scenes.

Only the deterministic mock is installed. It reads claim keys, uses and creator-written sentences;
it never receives source excerpts, so text inside a source cannot steer the script. A model-backed
adapter would implement the same `write` method and must be approved and registered here on purpose.
"""
from __future__ import annotations
from typing import Protocol

ROLES = ('hook', 'context', 'chart', 'explanation', 'counterpoint', 'close')
SECONDS = {'hook': 7, 'context': 11, 'chart': 14, 'explanation': 9, 'counterpoint': 10, 'close': 9}


class ScriptAdapter(Protocol):
    name: str
    calls_external_service: bool
    def write(self, brief: dict) -> list[dict]: ...


def line(text, kind='fact', claims=()): return {'text': text, 'kind': kind, 'claims': list(claims)}


class MockScriptAdapter:
    name = 'mock'; calls_external_service = False
    limits = ('The mock script adapter fills fixed English templates. It does not research, judge or translate.',)

    def write(self, brief: dict) -> list[dict]:
        a, b, metric = brief['from'], brief['to'], brief['metric']
        A, B = '{' + a['key'] + '}', '{' + b['key'] + '}'
        subject, defined = brief['subject'], brief['growth_defined']
        span = 'in one year' if brief['one_year'] else 'from {growth.interval}'
        scenes = []
        def add(role, heading, sentences, visual): scenes.append({'role': role, 'heading': heading, 'sentences': sentences, 'visual': visual, 'seconds': SECONDS[role]})

        lead = f"{subject}'s {metric} {{growth.move}} {span}." if defined else f"{subject}'s {metric} went from {A} to {B} {span}."
        add('hook', f'How fast did {subject} grow?' if defined else f'What changed at {subject}?',
            [line(lead, claims=['growth'] if defined else [a['key'], b['key']]), line('Here is what that number shows, and what it hides.', 'transition')],
            {'type': 'big_number', 'claims': ['growth' if defined else 'change']})
        context = [line(f'{subject} is a made-up company, so treat this as practice.', 'disclosure')] if brief['fictional'] else []
        add('context', 'Where it started', context + [line(f"In {{{a['key']}.period}}, its {metric} was {A}.", claims=[a['key']])], {'type': 'fact_card', 'claims': [a['key']]})
        chart = [line(f"In {{{b['key']}.period}}, {metric} reached {B}.", claims=[b['key']]), line(f'Against the {A} start, that is {{change.move}}.', claims=['change', a['key']])]
        if defined: chart.append(line('So the growth rate is {growth}.', claims=['growth']))
        add('chart', f'{metric[:1].upper()}{metric[1:]} by period', chart, {'type': 'comparison_bars', 'claims': [a['key'], b['key'], 'growth' if defined else 'change']})
        drivers = brief['drivers'][:3]
        if drivers: add('explanation', 'What changed', [line(d['sentence'] or f"{{{d['key']}.label}}: {{{d['key']}}}.", claims=[d['key']]) for d in drivers], {'type': 'fact_list', 'claims': [d['key'] for d in drivers]})
        else: add('explanation', 'What we do not know', [line('The source gives totals, not reasons.', 'opinion'), line('Treat any single explanation with care.', 'opinion')], {'type': 'message', 'claims': []})
        pair = brief['counterpoint']
        first = line(f'But {metric} is not profit.', 'opinion')
        if len(pair) == 2:
            m, n = pair
            add('counterpoint', f'{metric[:1].upper()}{metric[1:]} is not profit', [first, line(f"{{{m['key']}.label}} {{counter_change.verb}} from {{{m['key']}}} to {{{n['key']}}}.", claims=[m['key'], n['key'], 'counter_change'])], {'type': 'change_pair', 'claims': [m['key'], n['key'], 'counter_change']})
        elif len(pair) == 1:
            m = pair[0]
            add('counterpoint', f'{metric[:1].upper()}{metric[1:]} is not profit', [first, line(m['sentence'] or f"{{{m['key']}.label}} was {{{m['key']}}}.", claims=[m['key']])], {'type': 'fact_list', 'claims': [m['key']]})
        else: add('counterpoint', f'{metric[:1].upper()}{metric[1:]} is not profit', [first, line('Look for margins, cash and debt before you judge.', 'opinion')], {'type': 'message', 'claims': []})
        add('close', 'Remember both halves', [line(f'So the headline is {{growth}} {metric} growth {span}.' if defined else f'So the headline is {{change.move}}, {span}.', claims=['growth' if defined else 'change']),
            line('Check the sources before you share it.', 'transition')], {'type': 'recap', 'claims': (['growth'] if defined else ['change']) + (['counter_change'] if len(pair) == 2 else [])})
        return scenes


ADAPTERS: dict[str, ScriptAdapter] = {'mock': MockScriptAdapter()}


def get_adapter(name: str) -> ScriptAdapter:
    if name not in ADAPTERS: raise LookupError(f"Script adapter '{name}' is not approved or installed. Only 'mock' is available in this release.")
    return ADAPTERS[name]
