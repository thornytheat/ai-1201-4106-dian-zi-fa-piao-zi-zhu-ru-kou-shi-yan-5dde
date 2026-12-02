from pathlib import Path

from .contracts import InvoiceClientNeed, decode
from .invoice_rollouts.service import InvoiceEntrypointRegister
from .journey_facets.service import review_route_dictionary
from .channel_register.service import index_invoice_entrypoint
from .exposure_breaker.service import review_experiments
from .pipeline import evaluate_entry_edition

TITLE = '电子发票自助入口实验'
PACKAGE = 'invoice_entry'
ENTRY_LOOKUP = '/api/invoice/entry'
ENTRY_EXPOSURE_ENABLED = True


class InvoiceEntrypointDesk:
    def __init__(self, path):
        self.entry_registry = InvoiceEntrypointRegister(path, index_invoice_entrypoint, retire_invoice_entrypoint_withdrawals=False, validate=check_entry_publication)

    def health(self):
        entry_edition_id = self.entry_registry.current_entry()
        return {'service': PACKAGE, 'status': 'ready' if entry_edition_id else 'waiting-for-catalog', 'release': entry_edition_id}

    def seed(self, path):
        bundle = decode(Path(path).read_text(encoding='utf-8'))
        return self.entry_registry.publish(bundle['initial'])

    def search(self, entry_request_body, actor):
        invoice_client_need = InvoiceClientNeed.from_body(entry_request_body, actor)
        return self.entry_registry.decide(
            invoice_client_need, entry_request_body,
            lambda entry_edition, traffic, prior_entry_receipt: evaluate_entry_edition(entry_edition, invoice_client_need, traffic))


def check_entry_publication(entry_rules):
    review_route_dictionary(entry_rules)
    if entry_rules.get('experiments'):
        review_experiments(entry_rules)
