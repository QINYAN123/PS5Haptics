"""Frame-local features and scene arbitration for the vision worker."""
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from collections.abc import Mapping


@dataclass(frozen=True, slots=True)
class FrameContext:
    frame_id: int
    timestamp: float
    generation: int
    window: object
    is_hdr: bool
    backend: str
    regions: Mapping = field(default_factory=dict, compare=False)
    _cache: dict = field(default_factory=dict, init=False, compare=False, repr=False)

    def __post_init__(self):
        tiles = {}
        for key, image in self.regions.items():
            view = image.view()
            view.flags.writeable = False
            tiles[key] = view
        object.__setattr__(self, 'regions', MappingProxyType(tiles))

    def feature(self, key, compute):
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]


class Scene(StrEnum):
    INACTIVE = 'INACTIVE'
    MENU_SUPPRESSED = 'MENU_SUPPRESSED'
    BIKE = 'BIKE'
    ULT_FREEZE = 'ULT_FREEZE'
    COMBAT = 'COMBAT'
    EXPLORE = 'EXPLORE'


def classify(*, active=True, black=False, menu=False, bike=False, frozen=False, combat=False):
    if not active or black:
        return Scene.INACTIVE
    if menu:
        return Scene.MENU_SUPPRESSED
    if bike:
        return Scene.BIKE
    if frozen:
        return Scene.ULT_FREEZE
    return Scene.COMBAT if combat else Scene.EXPLORE


def interval(scene, fast=False, normal=.1):
    if scene in (Scene.INACTIVE, Scene.MENU_SUPPRESSED):
        return .25
    return 1 / 30 if fast else max(1 / 30, normal)
