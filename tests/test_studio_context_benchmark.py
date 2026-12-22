"""Synthetic-only benchmark and rubric tests; the live-mode branch uses test doubles."""
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio import context_benchmark as b


class ContextBenchmarkTests(unittest.TestCase):
    def test_default_runs_reproducibly_without_ollama_or_network(self):
        with patch('socket.socket', side_effect=AssertionError('network')), \
                patch('studio.qwen._ollama', side_effect=AssertionError('model')):
            a = b.run_fixture()
            self.assertEqual(a, b.run_fixture())
        self.assertEqual(a['mode'], 'deterministic_fixture')
        self.assertFalse(a['model_quality_measured'])
        self.assertFalse(a['comparison']['savings_claim'])
        self.assertIsNone(a['comparison']['observed_A_minus_C_tokens_on_these_tasks'])
        self.assertNotIn(b.PRIVATE, json.dumps(a))
        self.assertNotIn('RETENTION_DAYS = 21', json.dumps(a))
        for arm in b.ARMS:
            self.assertEqual(a['totals'][arm]['quality'], ['supported', 'supported', 'correct_abstention'])
            self.assertIsNone(a['totals'][arm]['total_observed_tokens'])
        self.assertGreater(a['totals']['B']['review_input_chars'], a['totals']['A']['review_input_chars'])
        self.assertLess(a['totals']['C']['review_input_chars'], a['totals']['A']['review_input_chars'])

    def test_b_reuses_a_byte_for_byte_c_shares_notes_and_verbatim_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            b._populate(root)
            pack = b.build_context(root, 'RETENTION_DAYS', max_chars=6000, limit=8)
            src = pack['sources']
            conditions = b._conditions('RETENTION_DAYS', src, b._fixture_notes(src, 'RETENTION_DAYS'))
        a, augmented, c = (conditions[k] for k in b.ARMS)
        self.assertEqual(b._json(a['evidence']), b._json(augmented['evidence']))
        self.assertEqual(augmented['notes'], c['notes'])
        self.assertTrue(c['notes'])
        self.assertTrue(set(b._lines(c['evidence'])).issubset(set(b._lines(a['evidence']))))
        n = len(b.SYSTEM) + len(b._json(c))
        report = b.run_fixture()
        measured = report['cases'][0]['arms']['C']
        self.assertEqual(measured['review_input_chars'], n)
        self.assertEqual(measured['heuristic_review_input_tokens'], (n + 3)//4)

    def test_rubric_refuses_guesses_wrong_lines_and_false_abstention(self):
        gold = b.GOLD['RETENTION_DAYS']
        right = {'value':gold[0], 'path':gold[1], 'line':gold[2]}
        evidence = [{'path':'settings.py', 'line':6, 'text':'RETENTION_DAYS = 21'}]
        self.assertEqual(b._score(right, gold, [], 'RETENTION_DAYS'), 'unsupported_or_wrong')
        self.assertEqual(b._score(right, gold, evidence, 'RETENTION_DAYS'), 'supported')
        self.assertEqual(b._score(dict(right, line=4), gold, evidence, 'RETENTION_DAYS'), 'unsupported_or_wrong')
        self.assertEqual(b._score(dict(right, line=True), gold, evidence, 'RETENTION_DAYS'), 'invalid')
        self.assertEqual(b._score(dict(right, extra='claim'), gold, evidence, 'RETENTION_DAYS'), 'invalid')
        forged = [dict(evidence[0], text='RETENTION_DAYS = 82')]
        self.assertEqual(b._score(right, gold, forged, 'RETENTION_DAYS'), 'unsupported_or_wrong')
        abstain = dict(value=None, path=None, line=None)
        self.assertEqual(b._score(abstain, gold, evidence, 'RETENTION_DAYS'), 'missed')
        self.assertEqual(b._score(abstain, b.GOLD['UPLOAD_TIMEOUT'], [], 'UPLOAD_TIMEOUT'), 'correct_abstention')
        self.assertEqual(b._score(right, b.GOLD['UPLOAD_TIMEOUT'], evidence, 'UPLOAD_TIMEOUT'), 'unsupported_or_wrong')

    def test_privacy_or_stale_evidence_aborts_before_any_reviewer(self):
        with patch.object(b, 'verify_context', return_value=False), \
                patch.object(b, '_cpu_review', side_effect=AssertionError('reviewer must not run')), \
                self.assertRaisesRegex(ValueError, 'stale'):
            b.run_fixture()
        source = {'id':1,'path':'safe.py','line':1,'end_line':1,'sha256':'0'*64,'text':b.PRIVATE}
        with patch.object(b, 'build_context', return_value={'sources':[source]}), \
                patch.object(b, 'verify_context', return_value=True), \
                patch.object(b, '_cpu_review', side_effect=AssertionError('privacy gate')), \
                self.assertRaisesRegex(ValueError, 'canary'):
            b.run_fixture()

    def test_unmatched_citations_cannot_add_new_source_to_b_or_c(self):
        src = dict(id=1, path='settings.py', line=6, end_line=6, sha256='1'*64, text='RETENTION_DAYS = 21')
        report = {'sources':[dict(src, id=31), dict(src, id=32, sha256='2'*64)],
                  'notes':[dict(source=31, anchor='S31L6', line=6, end_line=6, text='verified'),
                           dict(source=32, anchor='S32L6', line=6, end_line=6, text='stale')]}
        notes, dropped = b._align([src], report)
        self.assertEqual(notes, [dict(source=1, anchor='S1L6', line=6, end_line=6, text='verified')])
        self.assertEqual(dropped, 1)
        self.assertNotIn('stale', str(b._conditions('RETENTION_DAYS', [src], notes)))

    def test_no_model_access_without_explicit_safe_tag_and_isolation(self):
        with patch.object(b, '_validate_local', side_effect=AssertionError('touched Ollama')):
            for kw in (dict(model='qwen3:4b-instruct'), dict(model='qwen3:cloud', isolated=True),
                       dict(model='https://invalid.invalid', isolated=True), dict(model='deepseek', isolated=True)):
                with self.assertRaises(ValueError):
                    b.run_fixture(**kw)

    def test_mocked_local_run_charges_specialist_to_b_and_c_not_a(self):
        # No model or socket; these test-double token counters are NOT a benchmark result.
        def specialist(root, query, model, role):
            sources = b.build_context(root, query, max_chars=6000, limit=8)['sources']
            notes = b._fixture_notes(sources, query)
            return dict(sources=sources, notes=notes, input_tokens=25, output_tokens=5,
                        status='observations' if notes else 'insufficient_evidence')
        def reviewer(body, model):
            return b._cpu_review(body), 10, 4
        with patch.object(b, '_exclusive_default_port', return_value=nullcontext()), \
                patch.object(b, '_validate_local'), patch('studio.specialists.run_specialist', side_effect=specialist), \
                patch.object(b, '_model_review', side_effect=reviewer):
            report = b.run_fixture(model='qwen3:4b-instruct', isolated=True)
        for case in report['cases']:
            self.assertEqual(case['arms']['A']['total_observed_tokens'], 14)
            self.assertEqual(case['arms']['B']['total_observed_tokens'], 44)
            self.assertEqual(case['arms']['C']['total_observed_tokens'], 44)
        self.assertTrue(report['comparison']['strict_fixture_quality_and_metering_gate'])
        self.assertEqual(report['comparison']['observed_A_minus_C_tokens_on_these_tasks'], -90)
        self.assertFalse(report['comparison']['savings_claim'])

    def test_missing_counters_or_degraded_quality_disable_comparison(self):
        cases = b.run_fixture()['cases']
        self.assertFalse(b._summarize(cases, True)[1]['strict_fixture_quality_and_metering_gate'])
        for case in cases:
            for row in case['arms'].values():
                row['total_observed_tokens'] = 1
        cases[0]['arms']['C']['quality'] = 'unsupported_or_wrong'
        _, comparison = b._summarize(cases, True)
        self.assertFalse(comparison['strict_fixture_quality_and_metering_gate'])
        self.assertIsNone(comparison['observed_A_minus_C_tokens_on_these_tasks'])

    def test_bad_specialist_records_unknown_usage_runs_only_a_once_per_task(self):
        def reviewer(body, model):
            self.assertNotIn('notes', body)
            return b._cpu_review(body), 10, 4
        with patch.object(b, '_exclusive_default_port', return_value=nullcontext()), \
                patch.object(b, '_validate_local'), \
                patch('studio.specialists.run_specialist', side_effect=ValueError('credential-like-private-detail')) as sp, \
                patch.object(b, '_model_review', side_effect=reviewer) as judge:
            report = b.run_fixture(model='qwen3:4b-instruct', isolated=True)
        self.assertEqual((sp.call_count, judge.call_count), (3, 3))
        self.assertNotIn('credential-like-private-detail', json.dumps(report))
        self.assertEqual(report['evaluation_status'], 'partial')
        self.assertFalse(report['model_quality_measured'])
        self.assertIsNone(report['comparison']['observed_A_minus_C_tokens_on_these_tasks'])
        self.assertFalse(report['comparison']['savings_claim'])
        self.assertEqual(report['totals']['A']['passed'], 3)
        for case in report['cases']:
            self.assertEqual(case['note_stage']['status'], 'failed')
            self.assertIsNone(case['note_stage']['input_tokens'])
            self.assertEqual(case['arms']['A']['status'], 'completed')
            for k in ('B', 'C'):
                row = case['arms'][k]
                self.assertEqual((row['status'], row['quality']), ('blocked', 'not_scored'))
                self.assertFalse(row['review_attempted'])
                for field in ('review_input_chars', 'review_input_tokens', 'specialist_output_tokens',
                              'total_observed_tokens'):
                    self.assertIsNone(row[field])
        self.assertIsNone(report['totals']['C']['review_input_chars'])

    def test_verified_abstention_keeps_usage_all_arms_independently_reviewed(self):
        result = dict(sources=[], notes=[], input_tokens=44, output_tokens=7, status='insufficient_evidence')
        with patch.object(b, '_exclusive_default_port', return_value=nullcontext()), \
                patch.object(b, '_validate_local'), patch('studio.specialists.run_specialist', return_value=result), \
                patch.object(b, '_model_review', side_effect=RuntimeError('do-not-log-this')) as judge:
            report = b.run_fixture(model='qwen3:4b-instruct', isolated=True)
        self.assertEqual(judge.call_count, 9)  # All arms attempted once, no retry / free pass for abstention
        self.assertNotIn('do-not-log-this', json.dumps(report))
        for case in report['cases']:
            self.assertEqual(case['arms']['A']['status'], 'failed')
            self.assertEqual(case['arms']['A']['quality'], 'not_scored')
            self.assertIsNone(case['arms']['A']['review_output_tokens'])
            self.assertEqual(case['note_stage']['status'], 'verified_abstention')
            self.assertEqual(case['arms']['B']['specialist_output_tokens'], 7)
            self.assertIsNone(case['arms']['B']['total_observed_tokens'])

    def test_canary_in_specialist_reply_or_error_is_fatal_not_partial(self):
        with patch.object(b, '_exclusive_default_port', side_effect=lambda: nullcontext()), \
                patch.object(b, '_validate_local'), \
                patch.object(b, '_model_review', side_effect=AssertionError('a privacy boundary must stop all arms')):
            for bad in (ValueError(b.PRIVATE), {'sources':[], 'notes':[], 'hidden':b.PRIVATE}):
                with self.subTest(bad_type=type(bad).__name__), \
                        patch('studio.specialists.run_specialist', side_effect=[bad]), \
                        self.assertRaises(b.PrivacyBoundaryError) as error:
                    b.run_fixture(model='qwen3:4b-instruct', isolated=True)
                self.assertNotIn(b.PRIVATE, str(error.exception))

    def test_canary_in_invalid_local_reviewer_response_is_not_hidden_by_grader(self):
        with patch('studio.qwen._ollama', return_value={'done':True, 'message':{'content':b.PRIVATE}}), \
                self.assertRaises(b.PrivacyBoundaryError):
            b._model_review({'symbol':'x','evidence':[]}, 'qwen3:4b-instruct')

    def test_choice_reconstructs_only_visible_anchors_and_cannot_fix_wrong_value(self):
        rows = [dict(id=10, path='renamed.py', line=90, end_line=92, sha256='1'*64,
                     text='# no definition here\nOTHER = 4\nEXAMPLE_SIZE = 43')]
        conditions = b._conditions('EXAMPLE_SIZE', rows, [])
        raw, compact = conditions['A'], conditions['C']
        gold = ('43', 'renamed.py', 92)
        selected = {'anchor':'E3', 'value':'43'}
        self.assertEqual(raw['evidence'][2], compact['evidence'][0])
        self.assertEqual(b._resolve_choice(selected, compact), dict(value='43', path='renamed.py', line=92))
        for bad in (dict(anchor='E1', value='43'), dict(anchor='NONE', value='43'),
                    dict(anchor='renamed.py:92', value='43'), dict(anchor='E3', value=43)):
            self.assertIsNone(b._resolve_choice(bad, compact))
        wrong = b._resolve_choice(dict(selected, value='4'), compact)
        self.assertEqual(b._score(wrong, gold, compact['evidence'], 'EXAMPLE_SIZE'), 'unsupported_or_wrong')
        choice = b._resolve_choice(dict(anchor='E1', value='43'), raw)
        self.assertEqual(b._score(choice, gold, raw['evidence'], 'EXAMPLE_SIZE'), 'unsupported_or_wrong')

    def test_model_schema_offers_all_and_only_ids_not_values_or_gold_path(self):
        body = {'symbol':'TEMP_LABEL', 'evidence':[
            {'id':'E2','path':'other.md','line':4,'text':'TEMP_LABEL = "sample"'},
            {'id':'E9','path':'source.py','line':7,'text':'TEMP_LABEL = "mapped"'}]}
        with patch('studio.qwen._ollama', return_value={'done':True, 'message':{
                'content':'{"anchor":"E9","value":"mapped"}'}}) as local:
            answer, _, _ = b._model_review(body, 'qwen3:4b-instruct')
        schema = local.call_args.args[1]['format']
        self.assertEqual(schema['properties']['anchor']['enum'], ['NONE','E2','E9'])
        self.assertNotIn('enum', schema['properties']['value'])
        for hint in ('source.py','mapped','sample'):
            self.assertNotIn(hint, json.dumps(schema))
        self.assertEqual(answer, dict(path='source.py', line=7, value='mapped'))

    def test_narrower_specialist_citation_verified_no_oracle_repair(self):
        src = dict(id=1, path='settings.py', line=4, end_line=6, sha256='1'*64,
                   text='UNRELATED = 0\n# example\nRETENTION_DAYS = 21')
        specialist_src = dict(src, id=31, line=4, end_line=5)
        notes = [dict(source=31, anchor='S31L5', line=5, end_line=5, text='A comment, not a setting'),
                 dict(source=31, anchor='S31L6', line=6, end_line=6, text='Outside the specialist span'),
                 dict(source=31, anchor='S99L5', line=5, end_line=5, text='Wrong ID')]
        ok, dropped = b._align([src], {'sources':[specialist_src], 'notes':notes})
        self.assertEqual(dropped, 2)
        c = b._conditions('RETENTION_DAYS', [src], ok)['C']
        self.assertEqual(c['notes'][0]['anchors'], ['E2'])  # do not shift note to the gold line
        self.assertEqual([r['id'] for r in c['evidence']], ['E2','E3'])  # independent lexical retrieval

    def test_paired_bc_gate_is_independent_of_a_and_requires_complete_metered_passes(self):
        # Synthetic counter injection: no model run and no benchmark-performance claim.
        cases = b.run_fixture()['cases']
        for case, ac, bc, cc in zip(cases, (400,490,506), (600,610,625), (370,380,381)):
            for arm, tokens in (('A',ac),('B',bc),('C',cc)):
                case['arms'][arm]['total_observed_tokens'] = tokens
        cases[0]['arms']['A']['quality'] = 'unsupported_or_wrong'
        _, compare = b._summarize(cases, True)
        self.assertFalse(compare['strict_fixture_quality_and_metering_gate'])
        self.assertIsNone(compare['observed_A_minus_C_tokens_on_these_tasks'])
        self.assertTrue(compare['strict_BC_quality_and_metering_gate'])
        self.assertEqual(compare['observed_B_minus_C_tokens_on_these_tasks'], 704)
        self.assertFalse(compare['savings_claim'])
        self.assertFalse(b._summarize(cases, False)[1]['strict_BC_quality_and_metering_gate'])
        for arm, field, invalid in (('B','quality','missed'), ('C','quality','invalid'),
                                   ('B','status','blocked'), ('C','total_observed_tokens',None)):
            row = cases[0]['arms'][arm]
            with self.subTest(arm=arm, field=field), patch.dict(row, {field:invalid}):
                pair = b._summarize(cases, True)[1]
                self.assertFalse(pair['strict_BC_quality_and_metering_gate'])
                self.assertIsNone(pair['observed_B_minus_C_tokens_on_these_tasks'])
