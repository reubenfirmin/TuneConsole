"""User command configuration and the JSON delivered on stdin."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

PREFIX = 'command_definition:'
TriggerKind = Literal['manual', 'now_playing', 'playback_ended', 'play_complete',
                      'play_complete_already_liked', 'skip',
                      'like', 'dislike', 'enriched', 'grouped', 'regrouped',
                      'manual_playlist_add', 'mixtape_add', 'playlist_changed', 'command_exit']
TRIGGERS = {
    'manual': 'Manual only', 'now_playing': 'Now playing', 'playback_ended': 'Playback ended',
    'play_complete': 'Play complete',
    'play_complete_already_liked': 'Play complete - already liked',
    'skip': 'Skip', 'like': 'Like', 'dislike': 'Dislike',
    'enriched': 'Metadata enriched', 'grouped': 'First grouped', 'regrouped': 'Regrouped',
    'manual_playlist_add': 'Added to a playlist', 'mixtape_add': 'Added to a Mix Tape',
    'playlist_changed': 'Playlist changed', 'command_exit': 'Another command finished',
}

TRIGGER_HELP = {
    'manual': 'Runs only when you choose it for a track.',
    'now_playing': 'A track starts playing.',
    'playback_ended': 'Playback stops or the media ends, including skipped songs.',
    'play_complete': 'Playback exits at or after 85% of the song.',
    'play_complete_already_liked': 'A finished listen of an already liked song; avoids repeating the same script after a Like run in the past 24 hours.',
    'skip': 'A listen ends before it counts as complete.',
    'like': 'You newly like a song.',
    'dislike': 'You newly dislike a song.',
    'enriched': 'Saved track metadata changes after enrichment.',
    'grouped': 'A track joins a music group for the first time.',
    'regrouped': 'A track changes its music groups.',
    'manual_playlist_add': 'A track is added to a regular playlist.',
    'mixtape_add': 'A track is added to a Mix Tape.',
    'playlist_changed': 'A playlist is edited, reordered, or deleted.',
    'command_exit': 'Another saved command finishes with the chosen exit code.',
}


class CommandTrigger(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: TriggerKind = 'manual'
    command_id: str | None = None
    exit_code: int | None = None

    @model_validator(mode='after')
    def upstream(self):
        if self.kind == 'command_exit':
            if not self.command_id or self.exit_code is None:
                raise ValueError('Choose an upstream command and exit code')
        elif self.command_id is not None or self.exit_code is not None:
            raise ValueError('Upstream command applies only to an exit-code trigger')
        return self


class CommandDefinition(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=200)
    argv: list[str] = Field(min_length=1)
    enabled: bool = True
    triggers: list[CommandTrigger] = Field(default_factory=list)

    @model_validator(mode='after')
    def executable(self):
        if not self.argv[0].strip() or any('\0' in argument for argument in self.argv):
            raise ValueError('Provide an executable and valid arguments')
        kinds = [trigger.kind for trigger in self.triggers]
        if 'manual' in kinds:
            raise ValueError('Leave automatic events empty for a manual-only command')
        if len(kinds) != len(set(kinds)):
            raise ValueError('Select each event only once')
        return self

    def matches(self, kind):
        return any(trigger.kind == kind for trigger in self.triggers)
