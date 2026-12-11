"""Use the persisted artist and album links in Library search."""


def library_search(ctx, query):
    return ctx.store.search.omni_search(query)
