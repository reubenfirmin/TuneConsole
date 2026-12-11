"""Retained Vibe evaluation results owned separately from the model files."""
import json

from . import fao


def _encode(report):
    return json.dumps(report, separators=(',', ':')).encode()


class VibeAccuracyFiles:
    def __init__(self, model_root):
        self.root = model_root / 'accuracy'

    def _path(self, vibe):
        return self.root / (vibe + '.json')

    def read(self, vibe):
        try:
            return json.loads(fao.read(self._path(vibe)).bytes)
        except FileNotFoundError:
            return {'prediction_checks': {}, 'prediction_eligible': {}}

    def write(self, vibe, report):
        fao.write(self._path(vibe), _encode(report))

    def replace(self, vibe, previous, report):
        # Do not overwrite a report updated since evaluation began.
        with fao.prepare(self._path(vibe), _encode(report)) as pending:
            if self.read(vibe) != previous:
                return False
            try:
                pending.publish()
            except fao.FileChanged:
                return False
            return True

