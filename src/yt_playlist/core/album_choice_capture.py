"""Album menus reference one immutable pool, with only per-menu differences."""


def pool(items):
    # A list preserves the ranker's order through canonical JSON serialization.
    # The option ID is the browse identity, so store that value only once here.
    return [{key: value for key, value in item.items() if key != 'id'} for item in items]


def items(captured):
    return [{**value, 'id': value['browse_id']} for value in captured]


def options(offered, captured):
    """Keep live eligibility and selection results without copying prepared data.

    Features, companion tracks and sleeve metadata belong to the pool. Changes
    made by current eligibility checks and the selected hypotheses belong to
    this particular menu and override that original pool when it is read.
    """
    result = []
    indexed = {item['browse_id']: item for item in captured}
    for option in offered:
        identity = str(option['id'])
        original = indexed[identity]
        result.append({'id': identity, **{key: value for key, value in option.items()
            if key not in {'id', 'browse_id'} and (key not in original or original[key] != value)}})
    return result


def expand(offered, captured):
    indexed = {item['browse_id']: item for item in captured}
    return [{**indexed[str(option['id'])], **option} for option in offered]


def policy(value):
    # The prepared scores/features already have immutable custody. The learner
    # consumes the offered options; copying the entire unoffered candidate pool
    # here adds no observation. Keep the actual controls and selection outcome.
    return {key: item for key, item in value.items() if key != 'eligible_options'}
