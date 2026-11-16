"""Region category predicates use the existing frozen POI taxonomy."""
from shared.constants import TYPE_TO_CATEGORY
from .p1_direction import normalize_candidate

CATEGORIES = frozenset(TYPE_TO_CATEGORY.values()) - {'other', ''}


def is_category(value):
    return value in CATEGORIES


def category(place):
    attributes = normalize_candidate(place)
    return attributes['service_category'] or TYPE_TO_CATEGORY.get(attributes['service_subtype'], '')


def matches_type(place, value):
    actual = category(place) if is_category(value) else normalize_candidate(place)['service_subtype']
    return (actual == value, actual) if actual else (None, None)


def dimension_matches(place, dimension, value):
    if dimension == 'service_subtype':
        return matches_type(place, value)[0] is True
    if dimension == 'service_category':
        return category(place) == value
    return normalize_candidate(place)[dimension] == value
