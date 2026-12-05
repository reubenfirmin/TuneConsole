"""Assemble one Home batch from the current prepared inputs."""
from copy import deepcopy
from dataclasses import fields

from yt_playlist.rec.home_card_values import experiment_id


def menu_values(result):
    menu = {field.name: deepcopy(getattr(result, field.name)) for field in fields(result)
            if field.name not in ('choice_context', 'protos', 'slots')}
    menu['protos'] = deepcopy(result.protos)
    for proto in menu['protos']:
        proto['experiment_id'] = experiment_id(proto)
        proto['recipe'] = {**proto.get('recipe', {}), 'experiment_id': proto['experiment_id']}
    by_lane = {proto['lane']: proto for proto in menu['protos']}
    menu['slots'] = [{**deepcopy({key: value for key, value in slot.items() if key != 'proto'}),
                      'proto': by_lane[slot['proto']['lane']] if slot['proto'] else slot['proto']}
                     for slot in result.slots]
    return menu


