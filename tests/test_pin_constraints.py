"""Pin constraint file parsing, validation, placement and output-row padding."""
import contextlib
import io
from pathlib import Path
import unittest

from constraints import (ConstraintError, format_pcf, parse_pcf_text, pin_sort_key,
                         resolve)
from generate_schem import resolve_redstone_wires
from intermediate_circuit import IntermediateCircuit
from logic_gates import Gate
from netlist_parser import Graph, Vertex, VertexType, parse_yosys_json
from repeater_postprocessor import build_graph
from tests import test_latch_mapping


def bus_graph(inputs, outputs):
    """Inputs and outputs named like netlist_parser does for buses."""
    graph = Graph()
    for name in inputs:
        graph.add_vertex(Vertex(name, VertexType.INPUT, bits=[name]))
    for name in outputs:
        graph.add_vertex(Vertex(name, VertexType.OUTPUT, bits=[name]))
    return graph


def latch():
    # Ports: data, gate (inputs) and result (output) around one D latch.
    return test_latch_mapping.LatchMappingTests().parse_latch()


class ParseTests(unittest.TestCase):
    def test_comments_blank_lines_and_fields(self):
        pins = parse_pcf_text('# header\n\nset_io a[0]  4 0   # trailing\n  set_io sum 7 30\n', 'f.pcf')
        self.assertEqual([(p.name, p.x, p.z, p.line) for p in pins],
                         [('a[0]', 4, 0, 3), ('sum', 7, 30, 4)])
        self.assertEqual(pins[1].where, 'f.pcf:4')

    def test_errors_name_file_and_line(self):
        cases = {'set_io a 1 0\nplace a 1 0\n': 'f.pcf:2: unknown command',
                 'set_io a 1\n': 'f.pcf:1: expected',
                 'set_io a 1 0 extra\n': 'f.pcf:1: expected',
                 '\nset_io a x 0\n': 'f.pcf:2: coordinates must be integers',
                 'set_io a 0 0\nset_io a 2 0\n': 'f.pcf:2: duplicate pin \'a\' (first set at line 1)'}
        for text, message in cases.items():
            with self.subTest(text=text):
                with self.assertRaises(ConstraintError) as raised:
                    parse_pcf_text(text, 'f.pcf')
                self.assertIn(message, str(raised.exception))

    def test_bus_bits_sort_numerically(self):
        self.assertEqual(sorted(['b[10]', 'a', 'b[2]'], key=pin_sort_key), ['a', 'b[2]', 'b[10]'])


class ResolveTests(unittest.TestCase):
    graph = bus_graph(['a[0]', 'a[1]', 'a[2]', 'a[10]'], ['y[0]', 'y[1]'])

    def resolve(self, text, **kwargs):
        return resolve(parse_pcf_text(text, 'f.pcf'), self.graph, **kwargs)

    def assert_rejected(self, text, message, **kwargs):
        with self.assertRaises(ConstraintError) as raised:
            self.resolve(text, **kwargs)
        self.assertIn(message, str(raised.exception))

    def test_plan_splits_inputs_outputs_and_lists_unconstrained(self):
        plan = self.resolve('set_io a[1] 3 0\nset_io y[0] 0 12\nset_io y[1] 2 12\n')
        self.assertEqual(plan.inputs, {'a[1]': 3})
        self.assertEqual(plan.outputs, {'y[0]': 0, 'y[1]': 2})
        self.assertEqual(plan.output_z, 12)
        self.assertEqual(plan.unconstrained, ['a[0]', 'a[2]', 'a[10]'])
        self.assertIsNone(self.resolve('set_io a[0] 0 0\n').output_z)

    def test_unknown_name_lists_valid_pins(self):
        self.assert_rejected('set_io b[0] 0 0\n', "f.pcf:1: 'b[0]' is not a top-level port bit; "
                                                  "valid pins: a[0] a[1] a[2] a[10] y[0] y[1]")

    def test_layout_rules(self):
        self.assert_rejected('set_io a[0] -2 0\n', 'f.pcf:1: x must be >= 0')
        self.assert_rejected('set_io a[0] 0 3\n', "f.pcf:1: input 'a[0]' must be on the z=0 edge")
        self.assert_rejected('set_io y[0] 0 9\nset_io y[1] 2 10\n', 'need the same z')
        self.assert_rejected('set_io a[0] 4 0\nset_io a[1] 5 0\n', "f.pcf:2: 'a[1]' at x=5 is too close to 'a[0]'")
        # Inputs and outputs are on different edges, so they may share an x.
        self.resolve('set_io a[0] 4 0\nset_io y[0] 4 20\n')

    def test_strict_requires_every_pin(self):
        self.assert_rejected('set_io a[0] 0 0\n', '--strict-pins: no constraint for a[1], a[2], a[10], y[0], y[1]',
                             strict=True)


class PlacementTests(unittest.TestCase):
    def build(self, graph, text=None, placement='compact', pad_outputs=None):
        ic = IntermediateCircuit()
        with contextlib.redirect_stdout(io.StringIO()):
            ic.load_graph(graph)
            if text is not None:
                ic.set_pin_plan(resolve(parse_pcf_text(text), graph))
            ic.build_gates()
            ic.route_channels(workers=1, placement=placement, cache=False)
            if pad_outputs is not None:
                # The routed length is only known now; pad relative to it.
                ic.output_z_target = None
                ic.gen_circuit()
                ic.output_z_target = ic.natural_output_z + pad_outputs
            circuit, sources, gate_repeaters = ic.gen_circuit()
        return ic, circuit, sources, gate_repeaters

    def positions(self, ic):
        return {name: (x, z) for name, kind, x, z in ic.io_positions}

    def assert_io_blocks(self, ic, circuit):
        for name, kind, x, z in ic.io_positions:
            block = 'white_wool' if kind == 'input' else 'redstone_lamp'
            self.assertIn(block, circuit.blocks[(x, 0, z)], name)

    def test_unconstrained_layout_is_unchanged(self):
        ic, circuit, *_ = self.build(latch())
        constrained, again, *_ = self.build(latch(), '')
        self.assertEqual(ic.io_positions, constrained.io_positions)
        self.assertEqual(circuit.blocks, again.blocks)

    def test_swapped_and_odd_inputs_are_honoured(self):
        for text in ('set_io data 0 0\nset_io gate 4 0\n', 'set_io gate 3 0\nset_io data 7 0\n'):
            with self.subTest(text=text):
                ic, circuit, *_ = self.build(latch(), text)
                wanted = {p.name: (p.x, p.z) for p in parse_pcf_text(text)}
                self.assertEqual({k: v for k, v in self.positions(ic).items() if k in wanted}, wanted)
                self.assert_io_blocks(ic, circuit)

    def test_partial_constraints_place_the_rest_with_a_gap(self):
        ic, circuit, *_ = self.build(latch(), 'set_io gate 2 0\n')
        positions = self.positions(ic)
        self.assertEqual(positions['gate'], (2, 0))
        self.assertGreaterEqual(abs(positions['data'][0] - 2), 2)
        self.assert_io_blocks(ic, circuit)

    def test_seeded_row_keeps_gaps_around_a_wide_fixed_gate(self):
        ic = IntermediateCircuit()
        rows = [[Vertex(str(i), VertexType.INPUT, bits=[i]) for i in range(4)],
                [Vertex('sink' + str(i), VertexType.OUTPUT, bits=[3 - i]) for i in range(4)]]
        ic.vertex_layers = rows
        ic.v_to_layer = {v: i for i, vs in enumerate(rows) for v in vs}
        ic.gate_layers = [[Gate(w, 1, 1, 1, 1) for w in widths] for widths in ((1, 4, 2, 3), (2, 1, 3, 4))]
        for source, sink in zip(rows[0], reversed(rows[1])):
            source.add_next(sink)
            sink.add_before(source)
        ic.fixed_x = {rows[0][1]: 3, rows[1][3]: 13}
        ic.place_gates()
        budget = ic.placement_stats['row_width_budget']
        for vs, gs in zip(ic.vertex_layers, ic.gate_layers):
            for v, g in zip(vs, gs):
                if v in ic.fixed_x:
                    self.assertEqual(g.x_offset, ic.fixed_x[v])
                else:
                    self.assertEqual(g.x_offset % 2, 0)
            self.assertTrue(all(b.x_offset >= a.x_offset + a.size_x + 1 for a, b in zip(gs, gs[1:])))
            self.assertTrue(all(g.x_offset + g.size_x <= budget for g in gs))

    def test_output_row_is_padded_and_repowered(self):
        natural, *_ = self.build(latch())
        target = natural.natural_output_z + 20
        ic, circuit, sources, gate_repeaters = self.build(latch(), f'set_io result 6 {target}\n')
        self.assertEqual(self.positions(ic)['result'], (6, target))
        self.assert_io_blocks(ic, circuit)
        padded = range(ic.natural_output_z, target)
        for z in padded:
            self.assertIn('redstone_wire', circuit.blocks[(6, 0, z)])
            self.assertIn('white_wool', circuit.blocks[(6, -1, z)])
        # Same pre-processing as generate_schem: the long lead needs a repeater.
        block_map = {p: 'minecraft:redstone_wire' if 'repeater' in b and p not in gate_repeaters else b
                     for p, b in circuit.blocks.items()}
        with contextlib.redirect_stdout(io.StringIO()):
            _, repeaters = build_graph(resolve_redstone_wires(block_map), sources)
        self.assertTrue(any(x == 6 and z in padded for x, y, z in repeaters))

    def test_output_row_shorter_than_the_circuit_is_rejected(self):
        with self.assertRaisesRegex(ValueError, r'needs its output row at z>='):
            self.build(latch(), 'set_io result 2 1\n')

    def test_legacy_placement_rejects_constraints(self):
        with self.assertRaisesRegex(ValueError, 'compact placement'):
            self.build(latch(), 'set_io gate 0 0\n', placement='legacy')

    def test_written_pinout_round_trips(self):
        first, circuit, *_ = self.build(latch(), 'set_io data 0 0\nset_io gate 4 0\n')
        text = format_pcf(first.io_positions, source='latch.json')
        self.assertTrue(text.startswith('# verilog-mc pin constraints'))
        again, circuit_again, *_ = self.build(latch(), text)
        self.assertEqual(self.positions(again), self.positions(first))
        self.assertEqual(circuit_again.blocks, circuit.blocks)

    def test_adder_with_reversed_inputs_and_padded_outputs(self):
        path = Path(__file__).resolve().parents[1] / 'output' / 'adder4.json'
        if not path.exists():
            self.skipTest('Run make TOP=adder4 to generate the netlist')
        natural, *_ = self.build(parse_yosys_json(path))
        inputs = sorted((p for p in natural.io_positions if p[1] == 'input'), key=lambda p: p[2])
        outputs = [p for p in natural.io_positions if p[1] == 'output']
        lines = [f'set_io {name} {x} 0' for (name, *_), (_, _, x, _) in zip(inputs, reversed(inputs))]
        lines += [f'set_io {name} {x} 0' for name, _, x, _ in outputs]   # z set by pad_outputs
        ic, circuit, sources, gate_repeaters = self.build(parse_yosys_json(path), '\n'.join(lines),
                                                          pad_outputs=4)
        output_names = {name for name, *_ in outputs}
        wanted = {p.name: (p.x, ic.output_z_target if p.name in output_names else 0)
                  for p in parse_pcf_text('\n'.join(lines))}
        self.assertEqual(self.positions(ic), wanted)
        self.assert_io_blocks(ic, circuit)
        block_map = {p: 'minecraft:redstone_wire' if 'repeater' in b and p not in gate_repeaters else b
                     for p, b in circuit.blocks.items()}
        with contextlib.redirect_stdout(io.StringIO()):
            build_graph(resolve_redstone_wires(block_map), sources)


if __name__ == '__main__':
    unittest.main()
