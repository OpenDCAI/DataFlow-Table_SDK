"""Experimental bounded index beside, never instead of, complete supplied SQL."""

import json

import sqlglot
from sqlglot import exp

from worklist_calculation_context import CalculationContextWorklistGenerator


def metric_index(definition, columns, input_definitions, *, maximum_characters=1200):
    from supplied_metric_slices import metric_slices
    evidence = metric_slices(definition, columns, input_definitions=input_definitions,
                             maximum_characters=64000)
    notes, omitted = [], []
    for field in evidence['fields']:
        expressions = []
        for step in field['steps']:
            expression = sqlglot.parse_one(step['expression'], read='duckdb')
            if isinstance(expression, exp.Table):
                continue
            if isinstance(expression, exp.Alias) and isinstance(expression.this, exp.Column):
                if expression.alias.casefold() == expression.this.name.casefold():
                    continue
            value = step['expression']
            if value not in expressions:
                expressions.append(value)
        if not expressions:
            continue
        item = {'field': field['name'], 'calculation_chain': expressions}
        if len(json.dumps(notes + [item], ensure_ascii=False, separators=(',', ':'))) > maximum_characters:
            omitted.append(field['name'])
            continue
        notes.append(item)
    return {'fields': notes, 'omitted_field_names': omitted + [r['name'] for r in evidence['omitted_fields']],
            'scope': 'Quick index into the complete supplied SQL below. Read its joins, filters and grouping. '
                     'Shared output names do not certify the same business definition.',
            'model_calls': 0, 'full_sql_retained': True,
            'source_sha256': evidence.get('source', {}).get('source_sha256'),
            'reason': evidence['reason']}


def bounded_index_packet(packet, columns, definitions, *, maximum_characters=6000):
    indexed = json.loads(json.dumps(packet, ensure_ascii=False))
    for definition in indexed['documents']:
        index = metric_index(definition, columns, definitions)
        if index['fields']:
            definition['calculation_index'] = index
    while len(json.dumps(indexed, ensure_ascii=False)) > maximum_characters:
        removable = [row for row in indexed['documents'] if row.get('calculation_index', {}).get('fields')]
        if not removable:
            return None
        index = removable[-1]['calculation_index']
        removed = index['fields'].pop()
        index['omitted_field_names'].append(removed['field'])
        if not index['fields']:
            removable[-1].pop('calculation_index')
    return indexed if any(row.get('calculation_index', {}).get('fields') for row in indexed['documents']) else None


class MetricIndexContextWorklistGenerator(CalculationContextWorklistGenerator):
    metric_index_enabled = False

    def _augment_model_context(self, workspace, path, columns, source_documentation):
        augmented = super()._augment_model_context(workspace, path, columns, source_documentation)
        if not self.metric_index_enabled:
            return augmented
        context = json.loads(augmented)
        packet = context.get('related_calculation_definitions')
        receipt = {'model_path': path.relative_to(workspace).as_posix(), 'additional_model_calls': 0,
                   'full_sql_retained': True, 'context_changed': False}
        self.runtime_metadata.setdefault('metric_index', []).append(receipt)
        if not packet or not packet.get('documents'):
            receipt['reason'] = 'no_selected_supplied_calculation'
            return augmented
        indexed = bounded_index_packet(packet, columns, self._supplied_calculations)
        if indexed is None:
            receipt['reason'] = 'no_safe_index_fits_original_context_budget'
            return augmented
        encoded = len(json.dumps(indexed, ensure_ascii=False))
        context['related_calculation_definitions'] = indexed
        receipt.update(context_changed=True, reason='bounded_public_calculation_index',
                       serialized_reference_characters=encoded,
                       previous_serialized_reference_characters=len(json.dumps(packet, ensure_ascii=False)),
                       added_fields=sum(len(row.get('calculation_index', {}).get('fields', []))
                                        for row in indexed['documents']))
        return json.dumps(context, ensure_ascii=False)
