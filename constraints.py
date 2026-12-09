"""Pin constraints: fix where each top-level port bit sits on the floor plan.

The file uses a small PCF-style dialect (as in nextpnr/icestorm), one pin per line:

    # adder4.pcf
    set_io a[0]    0  0      # input wool at x=0 on the z=0 edge
    set_io sum[0]  4 70      # output lamp; every output shares one row

``<x> <z>`` are schematic-local coordinates of the input wool or output lamp
(y=0); (0, 0) is the WorldEdit paste origin. Names are the netlist names that
also appear on the IO signs: ``port[i]`` with a 0-based, LSB-first bit index, or
plain ``port`` for one-bit ports. Unlisted pins are placed automatically.
"""
from dataclasses import dataclass, field
from pathlib import Path
import re

from netlist_parser import VertexType


class ConstraintError(ValueError):
    pass


@dataclass(frozen=True)
class PinConstraint:
    name: str
    x: int
    z: int
    line: int = 0
    source: str = '<string>'

    @property
    def where(self):
        return f'{self.source}:{self.line}'


@dataclass
class PinPlan:
    inputs: dict = field(default_factory=dict)     # port-bit name -> x
    outputs: dict = field(default_factory=dict)    # port-bit name -> x
    output_z: int = None                           # shared output row, or None
    unconstrained: list = field(default_factory=list)


def pin_sort_key(name):
    """Order ``b[10]`` after ``b[9]``, and ports by name."""
    match = re.fullmatch(r'(.*)\[(\d+)\]', name)
    return (match.group(1), int(match.group(2))) if match else (name, -1)


def parse_pcf_text(text, source='<string>'):
    pins, seen = [], {}
    for number, raw in enumerate(text.splitlines(), 1):
        fields = raw.split('#', 1)[0].split()
        if not fields:
            continue
        where = f'{source}:{number}'
        if fields[0] != 'set_io':
            raise ConstraintError(f'{where}: unknown command {fields[0]!r} (expected set_io)')
        if len(fields) != 4:
            raise ConstraintError(f'{where}: expected "set_io <port[bit]> <x> <z>", got {len(fields)-1} argument(s)')
        name = fields[1]
        try:
            x, z = int(fields[2]), int(fields[3])
        except ValueError:
            raise ConstraintError(f'{where}: coordinates must be integers, got {fields[2]!r} {fields[3]!r}') from None
        if name in seen:
            raise ConstraintError(f'{where}: duplicate pin {name!r} (first set at line {seen[name]})')
        seen[name] = number
        pins.append(PinConstraint(name, x, z, number, source))
    return pins


def parse_pcf(path):
    path = Path(path)
    return parse_pcf_text(path.read_text(), str(path))


def resolve(constraints, graph, strict=False):
    """Check constraints against the netlist's ports and the layout rules."""
    kinds = {v.name: v.type for v in graph.vertices.values()
             if v.type in (VertexType.INPUT, VertexType.OUTPUT)}
    plan = PinPlan()
    by_name = {}
    for pin in constraints:
        if pin.name not in kinds:
            valid = ' '.join(sorted(kinds, key=pin_sort_key))
            raise ConstraintError(f'{pin.where}: {pin.name!r} is not a top-level port bit; valid pins: {valid}')
        if pin.x < 0:
            raise ConstraintError(f'{pin.where}: x must be >= 0, got {pin.x}')
        if kinds[pin.name] == VertexType.INPUT:
            if pin.z != 0:
                raise ConstraintError(f'{pin.where}: input {pin.name!r} must be on the z=0 edge, got z={pin.z}')
            plan.inputs[pin.name] = pin.x
        else:
            plan.outputs[pin.name] = pin.x
        by_name[pin.name] = pin

    output_rows = {by_name[name].z for name in plan.outputs}
    if len(output_rows) > 1:
        rows = ', '.join(f'{name} z={by_name[name].z} ({by_name[name].where})'
                         for name in sorted(plan.outputs, key=pin_sort_key))
        raise ConstraintError(f'All outputs share one row and need the same z: {rows}')
    plan.output_z = output_rows.pop() if output_rows else None

    # IO blocks are one wide; the placer keeps a block of air between them.
    for edge in (plan.inputs, plan.outputs):
        ordered = sorted(edge, key=edge.get)
        for left, right in zip(ordered, ordered[1:]):
            if edge[right] - edge[left] < 2:
                a, b = by_name[left], by_name[right]
                raise ConstraintError(f'{b.where}: {right!r} at x={b.x} is too close to {left!r} at x={a.x} '
                                      f'({a.where}); pins on one edge need at least 2 blocks between origins')

    plan.unconstrained = sorted((name for name in kinds if name not in by_name), key=pin_sort_key)
    if strict and plan.unconstrained:
        raise ConstraintError(f'--strict-pins: no constraint for {", ".join(plan.unconstrained)}')
    return plan


def format_pcf(positions, source=None):
    """``positions``: iterable of (name, kind, x, z), kind 'input' or 'output'."""
    rows = sorted(positions, key=lambda p: (p[1] != 'input', pin_sort_key(p[0])))
    width = max((len(name) for name, *_ in rows), default=0)
    lines = ['# verilog-mc pin constraints (PCF style)']
    if source:
        lines.append(f'# Pinout written from {source}')
    lines.append('# set_io <port[bit] | port> <x> <z>   schematic-local; (0, 0) = paste origin')
    kind = None
    for name, pin_kind, x, z in rows:
        if pin_kind != kind:
            kind = pin_kind
            lines.append(f'# {kind}s')
        lines.append(f'set_io {name:<{width}} {x:>3} {z:>3}')
    return '\n'.join(lines) + '\n'


def write_pcf(path, positions, source=None):
    Path(path).write_text(format_pcf(positions, source))
