from dataclasses import dataclass

from ..contracts import Rejected, encode, identifier, integer, object_value, words

ROUTED = 'invoice-routed'
SUPPORT = 'invoice-support'
STATES = (ROUTED, SUPPORT)
ACCEPTED, PARTIAL, REJECTED = 'accepted', 'partial', 'rejected'


@dataclass(frozen=True)
class TrialSample:
    """One lookup used to guard (or probe) a term-list revision.

    `expect` is the required serving state for a must-pass sample. `entry`
    optionally pins the channel that must be served, which is how "a sample that
    used to self-serve" is expressed. A sample without a visitor gets a
    distinct synthetic visitor so live bucket assignment still spreads samples
    across the experiment ranges.
    """

    sample_id: str
    query: str
    at: int
    options: dict
    expect: str
    entry: str | None = None

    @classmethod
    def from_body(cls, entry_request_body):
        data = object_value(entry_request_body, 'sample')
        unknown = data.keys() - {'id', 'query', 'at', 'options', 'expect', 'entry'}
        if unknown:
            raise Rejected('unknown-fields', 'unsupported sample fields: ' + ', '.join(sorted(unknown)))
        query = data.get('query')
        if not isinstance(query, str) or not 0 < len(query) <= 400:
            raise Rejected('invalid-query', 'sample query must contain between 1 and 400 characters')
        expect = data.get('expect')
        if expect not in STATES:
            raise Rejected('invalid-expectation', 'expect must be invoice-routed or invoice-support')
        entry = data.get('entry')
        if entry is not None:
            entry = identifier(entry, 'entry')
        return cls(identifier(data.get('id'), 'sample id'), query, integer(data.get('at'), 'at'),
                   object_value(data.get('options', {}), 'options'), expect, entry)


@dataclass(frozen=True)
class TrialBatch:
    """A proposed replacement term list and the guardrail it must satisfy.

    `aliases` is the full replacement alias dictionary (the 检索词表). `must_hold`
    names the samples that may not change state. `floor` is the minimum number of
    optional probes that must newly self-serve for the revision to be worth
    publishing.
    """

    trial_id: str
    aliases: dict
    samples: tuple[TrialSample, ...]
    must_hold: tuple[str, ...]
    floor: int
    base: int | None = None

    @classmethod
    def from_body(cls, entry_request_body):
        data = object_value(entry_request_body, 'trial')
        unknown = data.keys() - {'trial_id', 'aliases', 'samples', 'must_hold', 'floor', 'base'}
        if unknown:
            raise Rejected('unknown-fields', 'unsupported trial fields: ' + ', '.join(sorted(unknown)))
        aliases = object_value(data.get('aliases', {}), 'aliases')
        if any(not isinstance(key, str) or not isinstance(value, str) for key, value in aliases.items()):
            raise Rejected('invalid-dictionary', 'aliases must map text to text')
        raw_samples = data.get('samples', [])
        if not isinstance(raw_samples, list) or not raw_samples or len(raw_samples) > 100:
            raise Rejected('invalid-samples', 'samples must be a nonempty list of at most 100 lookups')
        samples = tuple(TrialSample.from_body(item) for item in raw_samples)
        if len({sample.sample_id for sample in samples}) != len(samples):
            raise Rejected('duplicate-sample', 'sample ids must be unique')
        must_hold = words(data.get('must_hold', []), 'must_hold')
        if not must_hold:
            raise Rejected('empty-must-hold', 'a trial needs at least one must-pass sample')
        if not set(must_hold) <= {sample.sample_id for sample in samples}:
            raise Rejected('unknown-sample', 'must_hold may only reference declared samples')
        floor = integer(data.get('floor', 0), 'floor', 0, 100)
        if floor > sum(sample.sample_id not in must_hold for sample in samples):
            raise Rejected('invalid-floor', 'floor exceeds the number of optional samples')
        base = integer(data['base'], 'base') if 'base' in data else None
        return cls(identifier(data.get('trial_id'), 'trial_id'), aliases, samples, must_hold, floor, base)


@dataclass(frozen=True)
class TrialSampleReport:
    sample_id: str
    must_hold: bool
    before_state: str
    proposed_state: str
    applied_state: str
    before_entry: str | None = None
    proposed_entry: str | None = None
    applied_entry: str | None = None
    variant: str | None = None
    reason: str | None = None
    held: bool = False
    recovered: bool = False

    def as_dict(self):
        return dict(self.__dict__)


def trial_signature(batch):
    """Canonical fingerprint of a batch; a reused trial id with new content conflicts."""
    return encode({'trial_id': batch.trial_id, 'aliases': batch.aliases,
                   'samples': [(sample.sample_id, sample.query, sample.at, sample.options, sample.expect, sample.entry)
                               for sample in batch.samples],
                   'must_hold': list(batch.must_hold), 'floor': batch.floor, 'base': batch.base})
