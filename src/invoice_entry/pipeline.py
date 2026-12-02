from dataclasses import replace

from .channel_register.service import retrieve_invoice_entrypoints
from .billing_cohorts.service import screen_invoice_entrypoints, visible_invoice_entrypoints
from .entry_selection.service import order_entry_matches
from .exposure_breaker.service import context_for_invoice_entrypoints
from .invoice_assignment.service import write_invoice_assignment
from .journey_facets.service import parse_entry_query


def evaluate_entry_edition(entry_edition, invoice_client_need, traffic):
    """Run one retrieval decision against an edition.

    Live lookups and trial lookups share this path so that a trial exercises the
    same query rewriting, recall, eligibility, experiment routing and selection
    as production.
    """
    entry_query = parse_entry_query(invoice_client_need, entry_edition.entry_rules)
    entry_visible, entry_exclusions = visible_invoice_entrypoints(entry_edition, entry_query)
    pool = retrieve_invoice_entrypoints(entry_query, entry_edition, entry_visible)
    entry_eligible_pool = screen_invoice_entrypoints(pool.entry_matches, entry_query, entry_edition.entry_rules)
    if entry_exclusions:
        entry_eligible_pool = replace(entry_eligible_pool, entry_rejections=entry_eligible_pool.entry_rejections | entry_exclusions)
    contextual = context_for_invoice_entrypoints(entry_eligible_pool.entry_eligible, entry_query, entry_edition, traffic)
    selected = order_entry_matches(contextual, entry_query, entry_edition.entry_rules)
    return write_invoice_assignment(entry_edition, entry_query, pool, entry_eligible_pool, contextual, selected)
