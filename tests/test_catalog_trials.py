import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.fixtures_local import CatalogCase
from invoice_entry.contracts import InvoiceEntrypointReader, Rejected
from invoice_entry.exposure_breaker.observations import assignments, bucket
from invoice_entry.portal import InvoiceEntrypointDesk
from invoice_entry.server import Credentials, make_server, routes

BASELINE = {'e invoice': 'digital receipt', 'e receipt': 'digital receipt', 'receipt desk': 'digital receipt'}
REQUEST_AT = 1796100000


def trial_body(trial_id, aliases, samples, must_hold, floor=0, base=None):
    body = {'trial_id': trial_id, 'aliases': aliases, 'samples': samples,
            'must_hold': must_hold, 'floor': floor}
    if base is not None:
        body['base'] = base
    return body


def sample(sample_id, query, expect='invoice-routed', options=None, entry=None, at=REQUEST_AT):
    value = {'id': sample_id, 'query': query, 'at': at, 'options': options or {}, 'expect': expect}
    if entry is not None:
        value['entry'] = entry
    return value


class TrialCase(CatalogCase):
    def trial(self, body):
        return self.portal.entry_registry.trial(body)

    def rules(self):
        return self.portal.entry_registry.entry_snapshot().entry_rules

    def search(self, visitor, request_id, at=REQUEST_AT):
        return self.portal.search({'query': 'e invoice channel:merchant', 'at': at,
                                   'options': {'visitor': visitor}, 'request_id': request_id},
                                  InvoiceEntrypointReader('reader', ('public',)))


class TestMustPassGuard(TrialCase):

    def test_revision_that_sends_a_self_serve_sample_to_support_rejects(self):
        # A term change that drops a must-pass sample out of self-service may not go live.
        outcome = self.trial(trial_body(
            'regress', BASELINE | {'e invoice': 'unfindable phrase'},
            [sample('must', 'e invoice channel:merchant')], ['must']))
        self.assertEqual(outcome['decision'], 'rejected')
        self.assertEqual(outcome['release'], 1)
        self.assertEqual(self.portal.entry_registry.current_entry(), 1)
        row = outcome['samples'][0]
        self.assertEqual((row['before_state'], row['proposed_state'], row['applied_state']),
                         ('invoice-routed', 'invoice-support', 'invoice-routed'))
        self.assertTrue(row['held'])

    def test_clean_revision_is_accepted_and_published(self):
        outcome = self.trial(trial_body('clean', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must']))
        self.assertEqual(outcome['decision'], 'accepted')
        self.assertEqual(outcome['release'], 2)
        self.assertEqual(self.rules()['invoice_client_need_aliases'], BASELINE)

    def test_recall_floor_blocks_an_empty_revision(self):
        outcome = self.trial(trial_body('floor', BASELINE,
                                        [sample('must', 'e invoice channel:merchant'),
                                         sample('new', 'cobalt channel:merchant')], ['must'], floor=1))
        self.assertEqual(outcome['decision'], 'rejected')
        self.assertIn('recall-below-floor', outcome['notes'])


class TestPartialRollout(TrialCase):

    def test_offending_term_is_rolled_back_and_others_go_live(self):
        outcome = self.trial(trial_body(
            'partial', BASELINE | {'cobalt': 'digital receipt', 'e invoice': 'unfindable phrase'},
            [sample('must', 'e invoice channel:merchant'),
             sample('new', 'cobalt channel:merchant')], ['must'], floor=1))
        self.assertEqual(outcome['decision'], 'partial')
        self.assertEqual(outcome['rolled_back'], ['e invoice'])
        self.assertEqual(outcome['kept_terms'], ['cobalt'])
        published = self.rules()['invoice_client_need_aliases']
        self.assertEqual(published['e invoice'], 'digital receipt')
        self.assertEqual(published['cobalt'], 'digital receipt')
        rows = {row['sample_id']: row for row in outcome['samples']}
        self.assertTrue(rows['must']['held'])
        self.assertTrue(rows['new']['recovered'])

    def test_combination_break_with_no_safe_subset_rejects_whole_batch(self):
        outcome = self.trial(trial_body(
            'stacked', BASELINE | {'digital': 'virtual', 'receipt': 'bill'},
            [sample('must', 'digital receipt label channel:merchant')], ['must']))
        self.assertEqual(outcome['decision'], 'rejected')
        self.assertIn('must-pass-breakage-not-attributable-to-term', outcome['notes'])
        self.assertEqual(self.portal.entry_registry.current_entry(), 1)


    def test_removing_an_alias_that_breaks_a_must_pass_sample_is_reverted(self):
        # Publish a recall alias, then trial a revision that drops it. The must-pass lookup only
        # routes through that alias, so reverting the deletion must bring it back.
        with_alias = BASELINE | {'paperless bill': 'digital receipt'}
        self.amend_entry(entry_edition_id=1, entry_rules={'invoice_client_need_aliases': with_alias})
        # Rev 2 published those aliases. Drop one while adding an unrelated term.
        outcome = self.trial(trial_body(
            'deleted', BASELINE | {'cobalt': 'digital receipt'},
            [sample('must', 'paperless bill channel:merchant'),
             sample('new', 'cobalt channel:merchant')], ['must'], floor=1))
        self.assertEqual(outcome['decision'], 'partial')
        self.assertEqual(outcome['rolled_back'], ['paperless bill'])
        self.assertEqual(outcome['kept_terms'], ['cobalt'])
        published = self.rules()['invoice_client_need_aliases']
        self.assertEqual(published['paperless bill'], 'digital receipt')
        self.assertEqual(published['cobalt'], 'digital receipt')


class TestFrozenVerdict(TrialCase):

    def test_late_exposure_cannot_change_a_returned_trial(self):
        body = trial_body('frozen', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must'])
        first = self.trial(body)
        response = self.search('late-visitor', 'late')
        if response['experiment']['recordable']:
            self.portal.entry_registry.exposure({'decision_id': 'late', 'shown_at': REQUEST_AT})
        reopened = InvoiceEntrypointDesk(self.path)
        self.assertEqual(reopened.entry_registry.trial(body), first)

    def test_reused_trial_id_with_new_content_conflicts(self):
        body = trial_body('once', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must'])
        self.trial(body)
        with self.assertRaises(Rejected) as conflict:
            self.trial(trial_body('once', BASELINE | {'x': 'digital receipt'},
                                  [sample('must', 'e invoice channel:merchant')], ['must']))
        self.assertEqual(conflict.exception.code, 'trial-id-in-use')

    def test_stale_base_is_reported(self):
        self.amend_entry(entry_rules={'review_note': 'advanced'})
        with self.assertRaises(Rejected) as conflict:
            self.trial(trial_body('stale', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must'], base=1))
        self.assertEqual(conflict.exception.code, 'stale-base')

    def test_later_publication_cannot_change_a_frozen_trial(self):
        body = trial_body('frozen-edit', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must'])
        first = self.trial(body)
        self.amend_entry(entry_edition_id=first['release'], entry_rules={'review_note': 'edited after the trial'})
        reopened = InvoiceEntrypointDesk(self.path)
        self.assertEqual(reopened.entry_registry.trial(body), first)


class TestBreakerIsolation(TrialCase):

    def _first_range(self):
        rules = self.entry_edition.entry_rules
        layer, ranges = assignments(rules)
        first = ranges[0]
        return rules, layer, first, first[3]

    def _trip_live(self, challenger, minimum):
        logged = 0
        for index in range(600):
            route = self.search(f'live-{index}', f'live-{index}')['experiment']
            if route['variant'] == challenger and route['recordable']:
                self.portal.entry_registry.exposure({'decision_id': f'live-{index}', 'shown_at': REQUEST_AT})
                logged += 1
                if logged == minimum:
                    return
        self.fail('could not trip the live breaker')

    def test_trial_cannot_latch_the_live_experiment(self):
        rules, layer, first, challenger = self._first_range()
        # An identity trial that never publishes must not add a latch.
        self.trial(trial_body('quiet', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must']))
        with self.portal.entry_registry.entry_connections.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM experiment_latches').fetchone()[0], 0)

    def test_trial_reports_live_breaker_but_leaves_latch_untouched(self):
        rules, layer, first, challenger = self._first_range()
        self._trip_live(challenger, rules['breaker_min_events'])
        probe = next(visitor for visitor in (f'probe-{n}' for n in range(2000))
                     if first[0] <= bucket(layer, visitor) < first[1])
        live = self.search(probe, 'probe')['experiment']
        self.assertEqual(live['reason'], 'ratio-breaker')
        # A trial sample in the same range sees the live latch (control) and must not write.
        outcome = self.trial(trial_body('sees-latch', BASELINE,
                                        [sample('must', 'e invoice channel:merchant',
                                                expect='invoice-routed', options={'visitor': probe})], ['must']))
        self.assertEqual(outcome['samples'][0]['reason'], 'ratio-breaker')
        with self.portal.entry_registry.entry_connections.transaction() as db:
            self.assertEqual(db.execute('SELECT experiment,tripped_at FROM experiment_latches').fetchall(),
                             [(live['key'], REQUEST_AT)])


class TestTrialConcurrency(TrialCase):

    def test_live_searches_keep_serving_while_a_trial_evaluates(self):
        from concurrent.futures import ThreadPoolExecutor
        body = trial_body('concurrent', BASELINE | {'cobalt': 'digital receipt'},
                          [sample('must', 'e invoice channel:merchant'),
                           sample('new', 'cobalt channel:merchant')], ['must'], floor=1)

        def live(index):
            return self.search(f'live-{index}', f'live-{index}')['state']

        with ThreadPoolExecutor(max_workers=8) as pool:
            trials = [pool.submit(self.trial, dict(body, trial_id=f'concurrent-{index}')) for index in range(4)]
            searches = [pool.submit(live, index) for index in range(40)]
            states = {future.result() for future in searches}
            outcomes = []
            for future in trials:
                try:
                    outcomes.append(future.result()['decision'])
                except Rejected as conflict:
                    outcomes.append(conflict.code)
        self.assertEqual(states, {'invoice-routed'})
        # Exactly one base wins and publishes; the others are told to retry.
        self.assertIn('accepted', outcomes)
        self.assertTrue(set(outcomes) <= {'accepted', 'trial-superseded'})
        self.assertEqual(self.portal.entry_registry.current_entry(), 2)


class TestTrialHttp(TrialCase):

    def setUp(self):
        super().setUp()
        self.http = make_server(self.portal, credentials=Credentials('operator-key', ()))
        thread = Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.origin = f'http://127.0.0.1:{self.http.server_port}'

    def post(self, path, data, credential=None):
        headers = {'Content-Type': 'application/json'}
        if credential:
            headers['Authorization'] = 'Bearer ' + credential
        try:
            with urlopen(Request(self.origin + path, data=json.dumps(data).encode(), headers=headers), timeout=3) as result:
                return result.status, json.load(result)
        except HTTPError as error:
            return error.code, json.load(error)

    def test_trial_route_requires_operator_and_returns_verdict(self):
        body = trial_body('http', BASELINE, [sample('must', 'e invoice channel:merchant')], ['must'])
        status, denied = self.post('/api/trials', body)
        self.assertEqual((status, denied['error']), (403, 'operator-required'))
        status, outcome = self.post('/api/trials', body, 'operator-key')
        self.assertEqual(status, 200)
        self.assertEqual(outcome['decision'], 'accepted')
        self.assertIn('/api/trials', routes()['POST'])
