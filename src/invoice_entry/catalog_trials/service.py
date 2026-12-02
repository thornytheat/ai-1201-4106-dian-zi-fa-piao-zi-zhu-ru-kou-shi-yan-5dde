"""Trial evaluation for a proposed term-list revision.

A trial re-uses the production split (same layer, ranges, shares, epoch, live
exposures and latches) but never writes to the live experiment. Traffic is read
from the same snapshot as the live decision; breaker latches fire only in the
trial's own memory, so a trial that trips cannot stop the live experiment. The
verdict is computed against one read snapshot and stored once under the trial
id; later exposures or catalogue edits do not change it.
"""

from dataclasses import dataclass, replace
from hashlib import blake2s

from ..contracts import InvoiceClientNeed, InvoiceEntrypointReader, Rejected
from ..journey_facets.formulation import dictionary, entry_tokens
from ..pipeline import evaluate_entry_edition
from .contracts import ACCEPTED, PARTIAL, REJECTED, ROUTED, SUPPORT, TrialSampleReport

_TRIAL_READER = InvoiceEntrypointReader('catalog-trial', ('public',))


def _visitor(sample):
    return 'trial-' + blake2s(sample.sample_id.encode(), digest_size=10).hexdigest()


class TrialTraffic:
    """Reads the live traffic snapshot, but latches only in memory."""

    def __init__(self, db):
        self.db = db
        self._latches: dict[str, int] = {}

    def entry_counts(self, experiment, since, until):
        return dict(self.db.execute(
            'SELECT variant,COUNT(*) FROM exposures WHERE experiment=? AND shown_at>=? AND shown_at<=? GROUP BY variant',
            (experiment, since, until),
        ))

    def frozen(self, experiment, entry_as_of):
        if experiment in self._latches and self._latches[experiment] <= entry_as_of:
            return True
        row = self.db.execute('SELECT tripped_at FROM experiment_latches WHERE experiment=?', (experiment,)).fetchone()
        return row is not None and row[0] <= entry_as_of

    def freeze(self, experiment, entry_as_of):
        self._latches[experiment] = min(self._latches.get(experiment, entry_as_of), entry_as_of)


@dataclass(frozen=True)
class _Evaluation:
    state: str
    entry: str | None
    variant: str | None
    reason: str | None


def _evaluate(edition, sample, traffic):
    body = {'query': sample.query, 'at': sample.at,
            'options': {'visitor': _visitor(sample)} | sample.options}
    need = InvoiceClientNeed.from_body(body, _TRIAL_READER)
    try:
        response = evaluate_entry_edition(edition, need, traffic)
    except Rejected as failure:
        return _Evaluation('error:' + failure.code, None, None, failure.code)
    items = response.get('items') or []
    entry = items[0].get('receipt_entry') if items else None
    experiment = response.get('experiment', {})
    return _Evaluation(response['state'], entry, experiment.get('variant'), experiment.get('reason'))


@dataclass(frozen=True)
class TrialDecision:
    outcome: str
    aliases: dict
    rolled_back: tuple[str, ...]
    kept_terms: tuple[str, ...]
    results: dict
    rows: tuple[TrialSampleReport, ...]
    notes: tuple[str, ...]


def _raw(canon):
    return {' '.join(key): ' '.join(value) for key, value in canon.items()}


def evaluate_trial(edition, db, batch):
    """Return a `TrialDecision` describing what should go live for this batch."""
    baseline_rules = edition.entry_rules
    proposed_rules = baseline_rules | {'invoice_client_need_aliases': batch.aliases}

    def run(rules, sample):
        return _evaluate(replace(edition, entry_rules=rules), sample, TrialTraffic(db))

    baseline = {sample.sample_id: run(baseline_rules, sample) for sample in batch.samples}
    proposed = {sample.sample_id: run(proposed_rules, sample) for sample in batch.samples}

    baseline_canon = dictionary(baseline_rules)
    proposed_canon = dictionary(proposed_rules)
    changed = {key for key in set(baseline_canon) | set(proposed_canon)
               if baseline_canon.get(key) != proposed_canon.get(key)}
    must_hold = set(batch.must_hold)
    broken = [sample for sample in batch.samples
              if sample.sample_id in must_hold and not _holds(sample, proposed[sample.sample_id])]

    notes: list[str] = []

    def rows(applied):
        result = []
        for sample in batch.samples:
            must = sample.sample_id in must_hold
            applied_state = applied[sample.sample_id]
            result.append(TrialSampleReport(
                sample_id=sample.sample_id, must_hold=must,
                before_state=baseline[sample.sample_id].state,
                proposed_state=proposed[sample.sample_id].state,
                applied_state=applied_state.state,
                before_entry=baseline[sample.sample_id].entry,
                proposed_entry=proposed[sample.sample_id].entry,
                applied_entry=applied_state.entry,
                variant=applied_state.variant, reason=applied_state.reason,
                held=(_holds(sample, applied_state) if must else False),
                recovered=(not must and baseline[sample.sample_id].state == SUPPORT and applied_state.state == ROUTED)))
        return tuple(result)

    def recovered(results):
        return sum(1 for sample in batch.samples
                   if sample.sample_id not in must_hold and baseline[sample.sample_id].state == SUPPORT
                   and results[sample.sample_id].state == ROUTED)

    def reject(reason):
        notes.append(reason)
        rolled = tuple(sorted(' '.join(key) for key in changed))
        return TrialDecision(REJECTED, dict(baseline_rules.get('invoice_client_need_aliases', {})),
                             rolled, (), baseline, rows(baseline), tuple(notes))
    if not broken:
        if recovered(proposed) < batch.floor:
            return reject('recall-below-floor')
        return TrialDecision(ACCEPTED, batch.aliases, (),
                             tuple(sorted(' '.join(key) for key in changed)), proposed, rows(proposed), tuple(notes))

    # Attribute each must-pass break to the individual changed terms that, when
    # reverted on their own, restore the sample. If a break cannot be blamed on a
    # single term (a combination whose pieces each still break it), no term
    # subset is safe and the whole batch is rolled back.
    culprits: set[tuple[str, ...]] = set()
    unattributable = []
    for sample in broken:
        tokens = entry_tokens(sample.query)
        repaired = False
        for key in changed:
            if not _contains(tokens, key):
                continue
            trial_canon = dict(proposed_canon)
            if key in baseline_canon:
                trial_canon[key] = baseline_canon[key]
            else:
                del trial_canon[key]
            evaluation = run(proposed_rules | {'invoice_client_need_aliases': _raw(trial_canon)}, sample)
            if _holds(sample, evaluation):
                culprits.add(key)
                repaired = True
        if not repaired:
            unattributable.append(sample.sample_id)

    if unattributable:
        return reject('must-pass-breakage-not-attributable-to-term')

    new_canon = dict(proposed_canon)
    for key in culprits:
        if key in baseline_canon:
            new_canon[key] = baseline_canon[key]
        else:
            new_canon.pop(key, None)
    kept = {key for key in changed if key not in culprits}
    if not kept:
        return reject('no-term-recovers-without-breakage')

    partial_rules = proposed_rules | {'invoice_client_need_aliases': _raw(new_canon)}
    partial = {sample.sample_id: run(partial_rules, sample) for sample in batch.samples}
    still_broken = [sample.sample_id for sample in batch.samples
                    if sample.sample_id in must_hold and not _holds(sample, partial[sample.sample_id])]
    if still_broken:
        return reject('partial-candidate-still-breaks-must-pass')
    if recovered(partial) < batch.floor:
        return reject('partial-candidate-below-floor')
    return TrialDecision(PARTIAL, _raw(new_canon), tuple(sorted(' '.join(key) for key in culprits)),
                         tuple(sorted(' '.join(key) for key in kept)), partial, rows(partial), tuple(notes))


def _holds(sample, evaluation):
    if evaluation.state != sample.expect:
        return False
    if sample.entry is not None:
        return evaluation.entry == sample.entry
    return True


def _contains(tokens, phrase):
    width = len(phrase)
    return width > 0 and any(tokens[index:index + width] == phrase for index in range(len(tokens) - width + 1))
