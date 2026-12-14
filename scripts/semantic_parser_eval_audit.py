"""Apply the original invalid-value exception policy to the new wire contract.

Same principle as the previous evaluator: business range/clock/date rejection is
valid for an invalid-input case; malformed JSON/schema and transport are not.
No test IDs, query patterns or expected field values participate in this audit.
"""

BUSINESS_ERRORS = ('Invalid clock', 'End time must', 'out of range', 'must be positive',
                   'Expected a positive integer', 'Invalid isoformat', 'does not match format',
                   'Invalid positive', 'month must be', 'hour must be', 'day must be')


def original_business_rejection(case, row, core, adapter):
    if case['policy'] != 'invalid' or row.get('exception') or row.get('transport_failure'):
        return False
    raw = row.get('raw_payload')
    if not isinstance(raw, dict): return False
    try:
        core.assemble(raw, row['query'], adapter.build_parser_context(row['context']) or {},
                      diagnostics={'rejected_fields': [], 'current_date': '2026-12-13'})
    except (ValueError, TypeError) as exc:
        return isinstance(exc, ValueError) and any(s in str(exc) for s in BUSINESS_ERRORS)
    return False


def audit(case, row, core, adapter):
    metadata = row.get('result', {}).get('semantic_validation') or {}
    kind = metadata.get('error_kind')
    if kind not in {'transport', 'output_contract', 'input'}:
        return row
    if original_business_rejection(case, row, core, adapter):
        row['business_rejection_audit'] = 'Original positive-value/clock/date rejection exception applies'
    else:
        row['passed'] = False
        row['errors'].append('Parser failure is not successful business clarification: ' + kind)
    return row
