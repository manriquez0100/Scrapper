"""Common contract for read-only, authenticated purchase readers."""
from dataclasses import asdict, dataclass
from typing import Protocol


class NeedsSignIn(Exception):
    pass


class StructureChanged(Exception):
    pass


@dataclass
class Shipment:
    store: str
    reference: str
    detailUrl: str
    bookTitle: str
    status: str                 # preparing / in_transit / delivered / review
    statusText: str
    arrivalText: str = ''
    arrivalFrom: str = ''
    arrivalTo: str = ''
    shippingAddress: str = ''  # Private: never included in public tracking.
    imageUrl: str = ''

    def as_dict(self):
        return asdict(self)


class ShipmentReader(Protocol):
    store: str
    label: str
    list_url: str

    def validate_url(self, url: str) -> str: ...
    def discover(self, html: str) -> list[str]: ...
    def parse(self, html: str, url: str, today=None) -> Shipment: ...
