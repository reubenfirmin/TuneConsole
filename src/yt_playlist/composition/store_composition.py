"""Application construction for a connection, separate from its SQLite lifecycle.

The session is the composition root's target. Controllers receive only their named
repositories, file owners and callbacks; rebinding reconstructs all of these together.
"""
from yt_playlist.core import file_paths
from collections import OrderedDict
from functools import partial
import os
import threading
import time

from yt_playlist.core import evidence_ledger
from yt_playlist.controllers.wikipedia_cards import WikipediaCards
from yt_playlist.controllers.artist_similarity import ArtistSimilarity
from yt_playlist.controllers.player_events import PlayerEvents
from yt_playlist.controllers.rec_model import RecommendationModel
from yt_playlist.controllers.playlist_recipes import PlaylistRecipes
from yt_playlist.controllers.embeddings import Embeddings
from yt_playlist.repos.embeddings import EmbeddingRepo
from yt_playlist.repos.embedding_files import EmbeddingFiles
from yt_playlist.controllers.search import Search
from yt_playlist.controllers.recommendation_refresh import RecommendationRefresh
from yt_playlist.controllers.recommendation_candidates import RecommendationCandidates
from yt_playlist.controllers.recommendation_eligibility import RecommendationEligibility
from yt_playlist.controllers.recommendation_evidence import RecommendationEvidence
from yt_playlist.controllers.recommendation_query import RecommendationQuery
from yt_playlist.controllers.recap import Recap
from yt_playlist.controllers.trends import Trends
from yt_playlist.controllers.summary_inputs import SummaryInputs
from yt_playlist.controllers.sync import LibrarySync
from yt_playlist.controllers.charts import Charts
from yt_playlist.controllers.readiness import Readiness
from yt_playlist.controllers.enrichment_queue import EnrichmentQueue
from yt_playlist.controllers.enrichment_reports import EnrichmentReports
from yt_playlist.controllers.album_descriptions import AlbumDescriptions
from yt_playlist.controllers.album_feedback import AlbumFeedback
from yt_playlist.controllers.listening_analytics import ListeningAnalytics
from yt_playlist.controllers.artists import Artists
from yt_playlist.controllers.collection import Collection
from yt_playlist.controllers.discovery import Discovery
from yt_playlist.controllers.tracks import Tracks
from yt_playlist.controllers.metadata_choices import MetadataChoices
from yt_playlist.repos.metadata_choices import MetadataChoiceRepo
from yt_playlist.repos.metadata_runtime_files import RuntimeMetadataFiles, root_for_database as metadata_runtime_root
from yt_playlist.controllers.playback_feedback import PlaybackFeedback
from yt_playlist.controllers.recommendation_ledger import RecommendationLedger
from yt_playlist.controllers.playback_contexts import PlaybackContexts
from yt_playlist.controllers.recommendation_impressions import RecommendationImpressions
from yt_playlist.repos.served_files import ServedFiles
from yt_playlist.core import album_feedback_outbox, collection_recovery
from yt_playlist.repos import metadata_runtime_files, recommendation_outputs, served_facts
from yt_playlist.repos.actions import ActionRepo
from yt_playlist.repos.album_descriptions import AlbumDescriptionsRepo
from yt_playlist.repos.audio_vibes import AudioVibesRepo
from yt_playlist.controllers.audio_vibes import AudioVibes
from yt_playlist.repos.artists import ArtistRepo
from yt_playlist.repos.charts import ChartsRepo
from yt_playlist.repos.collection import CollectionRepo
from yt_playlist.repos.cluster_evidence import ClusterEvidenceRepo
from yt_playlist.repos.enrichment import EnrichmentRepo
from yt_playlist.repos.enrichment_queue import EnrichmentQueueRepo
from yt_playlist.repos.enrichment_reports import EnrichmentReportsRepo
from yt_playlist.repos.enrichment_state import EnrichmentStateRepo
from yt_playlist.repos.genres import GenreRepo
from yt_playlist.controllers.genres import Genres
from yt_playlist.repos.history import HistoryRepo
from yt_playlist.repos.accounts import AccountRepo
from yt_playlist.controllers.accounts import Accounts
from yt_playlist.repos.group_preparation import GroupPreparationRepo
from yt_playlist.repos.overlaps import OverlapRepo
from yt_playlist.repos.playlists import PlaylistRepo
from yt_playlist.repos.playlist_mirrors import PlaylistMirrorRepo
from yt_playlist.controllers.youtube.playlists import YouTubeController
from yt_playlist.controllers.playlists import Playlists
from yt_playlist.repos.player_events import PlayerEventsRepo
from yt_playlist.repos.rec_model import RecModelRepo
from yt_playlist.repos.rec_query import RecQueryRepo
from yt_playlist.repos.recap import RecapRepo
from yt_playlist.repos.rec_candidates import RecCandidatesRepo
from yt_playlist.repos.rec_eligibility import RecEligibilityRepo
from yt_playlist.repos.rec_evidence import RecEvidenceRepo
from yt_playlist.repos.rec_ledger import RecLedgerRepo
from yt_playlist.repos.rec_proposals import RecProposalsRepo
from yt_playlist.repos.home_cache import HomeCacheRepo
from yt_playlist.repos.recommendation_publications import RecommendationPublicationsRepo
from yt_playlist.controllers.recommendation_publications import RecommendationPublications
from yt_playlist.core.recommendation_files import RecommendationFiles
from yt_playlist.repos.rec_signals import RecSignalsRepo
from yt_playlist.repos.playlist_recipes import PlaylistRecipesRepo
from yt_playlist.repos.artist_similarity import ArtistSimilarityRepo
from yt_playlist.repos.rec_refresh import RecRefreshRepo
from yt_playlist.repos.prepared_content import PreparedContentRepo
from yt_playlist.controllers.prepared_content import PreparedContent
from yt_playlist.repos.musical_profiles import MusicalProfilesRepo
from yt_playlist.repos.vibe_predictions import VibePredictionsRepo
from yt_playlist.repos.road_trip import RoadTripRepo
from yt_playlist.controllers.road_trip import RoadTrips
from yt_playlist.repos.discovery import DiscoveryRepo
from yt_playlist.repos.search import SearchRepo
from yt_playlist.repos.settings import SettingsRepo
from yt_playlist.repos.radio_checkpoints import RadioCheckpointRepo
from yt_playlist.controllers.radio_checkpoints import RadioCheckpoints
from yt_playlist.controllers.retention import Retention
from yt_playlist.repos.sync import SyncRepo
from yt_playlist.repos.readiness import ReadinessRepo
from yt_playlist.repos.radio_catalog import RadioCatalogRepo
from yt_playlist.repos.summary_inputs import SummaryInputsRepo
from yt_playlist.repos.listening_analytics import ListeningAnalyticsRepo
from yt_playlist.repos.group_evidence import GroupEvidenceRepo
from yt_playlist.repos.album_feedback import AlbumFeedbackRepo
from yt_playlist.repos.playback_feedback import PlaybackFeedbackRepo
from yt_playlist.repos.tracks import TrackRepo
from yt_playlist.repos.catalog_grooming import CatalogGroomingRepo
from yt_playlist.repos.local_sources import LocalSourcesRepo
from yt_playlist.repos.recording_associations import RecordingAssociationsRepo
from yt_playlist.repos.trends import TrendsRepo
from yt_playlist.repos.tv_preparation import TVPreparationRepo
from yt_playlist.repos.wiki import WikiRepo

_PERMANENT_WEIGHTS_LOCK = threading.Lock()
_PERMANENT_WEIGHTS_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_PERMANENT_WEIGHTS_MAX = 16


def _cached_permanent_weights(store, surface):
    if getattr(store, '_db_path', None) is not None:
        from yt_playlist.core.file_paths import document_record_path as record_path
        from yt_playlist.repos.state_document_files import LISTENER

        if LISTENER.available(store.conn):
            ref = LISTENER.reference(store.conn, 'permanent')
            if ref is not None:
                try:
                    st = os.stat(record_path(LISTENER.directory(store.conn), ref[0]))
                    key = (str(store._db_path), tuple(ref), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                except OSError:
                    key = None
                if key is not None:
                    with _PERMANENT_WEIGHTS_LOCK:
                        cached = _PERMANENT_WEIGHTS_CACHE.get(key)
                        if cached is not None:
                            _PERMANENT_WEIGHTS_CACHE.move_to_end(key)
                            return {'weights': dict(cached)}
                loaded = store.rec_proposals.proposal_fields(surface, ('weights',))
                weights = (loaded or {}).get('weights')
                if key is not None and isinstance(weights, dict):
                    with _PERMANENT_WEIGHTS_LOCK:
                        _PERMANENT_WEIGHTS_CACHE[key] = dict(weights)
                        _PERMANENT_WEIGHTS_CACHE.move_to_end(key)
                        while len(_PERMANENT_WEIGHTS_CACHE) > _PERMANENT_WEIGHTS_MAX:
                            _PERMANENT_WEIGHTS_CACHE.popitem(last=False)
                    return {'weights': dict(weights)}
                return loaded
    return store.rec_proposals.proposal_fields(surface, ('weights',))


def bind(self):
        """Construct the application owners against one supplied database session."""
        from yt_playlist.core.onboarding_progress import OnboardingProgress
        source = getattr(self, '_evidence_source', self)
        onboarding_lock = getattr(source, '_onboarding_progress_lock', None)
        if onboarding_lock is None:
            onboarding_lock = threading.RLock()
            source._onboarding_progress_lock = onboarding_lock
        self.onboarding_progress = OnboardingProgress(
            file_paths.root_for_database(self._db_path, self._evidence_key, 'onboarding'), onboarding_lock)
        from yt_playlist.library import onboarding_evidence
        # Each repository shares this connection and lock; consumers name its owner explicitly.
        # Application admission completes bounded migrations before binding.
        self.overlaps = OverlapRepo(self)
        from yt_playlist.controllers.settings import Settings
        from yt_playlist.repos import metadata_runtime_files, profile_files, sample_files
        from yt_playlist.repos.audio_metadata_files import AudioMetadataFiles
        recommendation_files = RecommendationFiles(recommendation_outputs.root_for_database(self._db_path, self._evidence_key))
        recovery_files = collection_recovery.RecoveryFiles(
            collection_recovery.root_for_database(self._db_path, self._evidence_key))
        runtime_metadata_files = RuntimeMetadataFiles(metadata_runtime_root(self._db_path, self._evidence_key))
        audio_metadata_files = AudioMetadataFiles(
            metadata_runtime_files.root_for_database(self._db_path, self._evidence_key))
        samples = sample_files.SampleFiles(sample_files.root_for_database(self._db_path, self._evidence_key))
        self.settings = Settings(SettingsRepo(self), recommendation_files, recovery_files,
            onboarding_configuration=lambda: onboarding_evidence.configuration(self, time.time()))
        self.metadata_choices = MetadataChoices(MetadataChoiceRepo(self), runtime_metadata_files)
        from yt_playlist.controllers.artist_state import ArtistState
        from yt_playlist.repos.artist_state import ArtistStateRepo
        self.artist_state = ArtistState(ArtistStateRepo(self))
        self.artists = Artists(ArtistRepo(self), self.artist_state,
            lambda previous, target, **options: self.discovery.reconcile_artist(previous, target, **options))
        self.rec_eligibility = RecommendationEligibility(RecEligibilityRepo(self), self.settings)
        from yt_playlist.controllers.recommendation_proposals import RecommendationProposals
        from yt_playlist.repos.recommendation_reports import RecommendationReportsRepo
        from yt_playlist.repos.album_notes import AlbumNotesRepo
        self.listening_analytics = ListeningAnalytics(ListeningAnalyticsRepo(self), recommendation_files,
            recommendation_outputs.read, recommendation_files.exists)
        from yt_playlist.controllers.group_evidence import GroupEvidence
        from yt_playlist.core import group_admission
        from yt_playlist.repos import home_outputs
        self.group_evidence = GroupEvidence(GroupEvidenceRepo(self), lambda: self.rec_ledger.evidence(),
            partial(group_admission.admission, self),
            partial(recommendation_outputs.OrphanCollector, recommendation_files.root),
            lambda: self._lock)
        from yt_playlist.controllers.home_outputs import HomeOutputs
        self.home_cache = HomeOutputs(HomeCacheRepo(self), recommendation_files,
                                      lambda *args: home_outputs.read_manifest(*args))
        self.rec_proposals = RecommendationProposals(RecProposalsRepo(self), RecommendationReportsRepo(self),
            AlbumNotesRepo(self), recommendation_files, self.listening_analytics, self.home_cache,
            lambda: self.recommendations)
        from yt_playlist.controllers.choice_findings import ChoiceFindings
        self.choice_findings = ChoiceFindings(self.rec_proposals,
            published=lambda now: onboarding_evidence.choices(self, now))
        from yt_playlist.controllers.album_notes import AlbumNotes
        self.album_notes = AlbumNotes(AlbumNotesRepo(self), self.rec_proposals,
            paused=lambda: self.activity_paused or self.__dict__.get('_query_only', False))
        self.genres = Genres(GenreRepo(self))
        from yt_playlist.controllers.albums import Albums
        from yt_playlist.repos.albums import AlbumRepo
        self.albums = Albums(AlbumRepo(self), self.artists, self.genres)
        self.playlist_recipes = PlaylistRecipes(PlaylistRecipesRepo(self), recovery_files, lambda: self._lock)
        self.road_trip = RoadTrips(RoadTripRepo(self), recovery_files, self.artists)
        from yt_playlist.controllers.recording_keys import RecordingKeys
        from yt_playlist.repos.recording_keys import RecordingKeysRepo
        from yt_playlist.controllers.listening_calendar import ListeningCalendar
        from yt_playlist.repos.listening_calendar import ListeningCalendarRepo
        self.listening_calendar = ListeningCalendar(ListeningCalendarRepo(self))
        self.recording_keys = RecordingKeys(RecordingKeysRepo(self), self.playlist_recipes,
            self.road_trip, self.listening_calendar)
        tracks = TrackRepo(self)
        self.tracks = Tracks(tracks, self.metadata_choices, self.artists, self.albums, self.recording_keys,
            lambda *args, **kwargs: self.recording_associations.associate(*args, **kwargs), settings=self.settings,
            local_sources=LocalSourcesRepo(self), grooming=CatalogGroomingRepo(self),
            record_metadata=lambda *args, **kwargs: self.enrichment_state.record_metadata_observations(*args, **kwargs),
            library_changed=lambda now: onboarding_evidence.library_changed(self, now),
            first_sounds=lambda now: onboarding_evidence.first_sounds(self, now))
        self.discovery = Discovery(DiscoveryRepo(self), self.artists, self.rec_eligibility,
            recovery_files,
            tracks=self.tracks, albums=self.albums, genres=self.genres,
            metadata=self.metadata_choices, keys=self.recording_keys, proposals=self.rec_proposals,
            progress=self.onboarding_progress)
        self.recap = Recap(RecapRepo(self), self.genres)
        self.radio_checkpoints = RadioCheckpoints(RadioCheckpointRepo(self), self.tracks,
            recovery_files,
            lambda: self._lock, evidence=lambda: self.rec_ledger.evidence())
        self.sync = LibrarySync(SyncRepo(self),
            recovery_files,
            changed=lambda now: onboarding_evidence.library_changed(self, now))
        self.radio_catalog = RadioCatalogRepo(self)
        self.summary_inputs = SummaryInputs(SummaryInputsRepo(self), self.settings)
        self.playback_feedback = PlaybackFeedback(PlaybackFeedbackRepo(self),
            getattr(self, '_evidence_source', self)._playback_feedback, self)
        from yt_playlist.controllers.actions import Actions
        from yt_playlist.core.action_backup_files import ActionBackupFiles
        action_root = collection_recovery.root_for_database(self._db_path, self._evidence_key)
        self.actions = Actions(ActionRepo(self), recovery_files, ActionBackupFiles(action_root),
            str(self._db_path) if self._db_path else f'memory-{id(self.conn)}', lambda: self._lock)
        self.accounts = Accounts(AccountRepo(self), paused=lambda: self.activity_paused)
        from yt_playlist.controllers.album_aliases import AlbumAliases
        from yt_playlist.repos.album_aliases import AlbumAliasesRepo
        aliases = AlbumAliases(AlbumAliasesRepo(self), self.albums, self.discovery,
            lambda target, retired, now: self.album_feedback.merge_albums(target, retired, now), lambda: self._lock)
        self.collection = Collection(CollectionRepo(self), self.albums, aliases,
            first_sounds=lambda now: onboarding_evidence.first_sounds(self, now))
        self.album_feedback = AlbumFeedback(AlbumFeedbackRepo(self), partial(album_feedback_outbox.fence, self))
        self.cluster_evidence = ClusterEvidenceRepo(self)
        from yt_playlist.library.listening_evidence import response_index
        from yt_playlist.rec.rec_params import exit_rules
        self.player_events = PlayerEvents(PlayerEventsRepo(self), rules=partial(exit_rules, self),
                                          responses=partial(response_index, self))
        self.embeddings = Embeddings(EmbeddingRepo(self), EmbeddingFiles(
            file_paths.root_for_database(self._db_path, self._evidence_key, 'embeddings')))
        from yt_playlist.library.listening_window import active_session, first_steering_session
        from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
        self.rec_model = RecommendationModel(RecModelRepo(self), self.settings, self.player_events,
            self.genres, self.embeddings, recovery_files, lambda: self._lock,
            active_session=lambda now: active_session(self, now),
            first_session=lambda at, until: first_steering_session(self, at, until),
            permanent=lambda: self.memoized_read('listener-permanent-weights',
                lambda: _cached_permanent_weights(self, PERMANENT_SURFACE)))
        from yt_playlist.controllers.recording_associations import RecordingAssociations
        self.recording_associations = RecordingAssociations(RecordingAssociationsRepo(self), self.metadata_choices,
            self.recording_keys, self.discovery, self.listening_calendar, self.rec_model, ratings=tracks)
        from yt_playlist.controllers.tv_preparation import TVPreparation
        self.tv_preparation = TVPreparation(TVPreparationRepo(self))
        from yt_playlist.controllers.tv_state import TVState
        from yt_playlist.repos.tv_state import TVStateRepo
        self.tv = TVState(TVStateRepo(self))
        self.rec_query = RecommendationQuery(RecQueryRepo(self), self.genres, self.rec_eligibility, self.artists)
        self.readiness = Readiness(ReadinessRepo(self), self.rec_eligibility)
        self.rec_candidates = RecommendationCandidates(RecCandidatesRepo(self), self.rec_eligibility)
        self.rec_evidence = RecommendationEvidence(RecEvidenceRepo(self), self.rec_eligibility, self.genres,
            read_view=self.read_view, read_only=getattr(self, '_read_only', False))
        from yt_playlist.controllers.evidence_ledger import EvidenceLedger
        from yt_playlist.repos.evidence_files import EvidenceFileRepo
        self.evidence_files = EvidenceFileRepo(getattr(self, '_evidence_source', self))
        ledger_repository = RecLedgerRepo(self)
        self.rec_ledger = RecommendationLedger(ledger_repository, lambda: self._lock,
            measured_exits=self.player_events.measured_exits,
            playback=PlaybackContexts(ledger_repository, self.tracks, self.collection, lambda: self._lock),
            impressions=RecommendationImpressions(ledger_repository, ServedFiles(
                served_facts.root_for_database(self._db_path, self._evidence_key)), lambda: self._lock),
            ledger_factory=partial(EvidenceLedger, self.evidence_files,
                evidence_ledger.root_for_database(self._db_path, self._evidence_key)))
        self.album_descriptions = AlbumDescriptions(AlbumDescriptionsRepo(self))
        self.rec_signals = RecSignalsRepo(self)
        self.artist_similarity = ArtistSimilarity(ArtistSimilarityRepo(self), self.artists)
        self.rec_refresh = RecommendationRefresh(RecRefreshRepo(self))
        self.prepared_content = PreparedContent(PreparedContentRepo(self), self.discovery, self.rec_refresh)
        from yt_playlist.controllers.vibe_predictions import VibePredictions
        from yt_playlist.controllers.vibe_models import VibeModels
        from yt_playlist.repos.vibe_models import VibeModelsRepo
        from yt_playlist.controllers.musical_profiles import MusicalProfiles
        from yt_playlist.core import vibe_model_files
        from yt_playlist.composition import vibe_provenance
        provenance_files = vibe_provenance.ProvenanceFiles(
            file_paths.root_for_database(self._db_path, self._evidence_key, 'vibe-provenance'))
        self.vibe_models = VibeModels(VibeModelsRepo(self), vibe_model_files.VibeModelFiles(
            file_paths.root_for_database(self._db_path, self._evidence_key, 'vibe-models')),
            file_repository=VibeModelsRepo(getattr(self, '_evidence_source', self)))
        self.vibe_predictions = VibePredictions(VibePredictionsRepo(self), provenance_files,
            samples,
            audio_metadata_files, self.vibe_models,
            self.rec_refresh, self.genres,
            file_repository=VibePredictionsRepo(getattr(self, '_evidence_source', self)))
        self.musical_profiles = MusicalProfiles(MusicalProfilesRepo(self),
            profile_files.ProfileFiles(file_paths.root_for_database(self._db_path, self._evidence_key, 'profiles')),
            audio_metadata_files, self.vibe_predictions, self.rec_refresh,
            file_repository=MusicalProfilesRepo(getattr(self, '_evidence_source', self)))
        self.charts = Charts(ChartsRepo(self), presentation=self.tracks.recording_presentation)
        hooks = self.command_hooks
        self.playlists = Playlists(PlaylistRepo(self), self.tracks, self.radio_checkpoints, lambda: self._lock,
            snapshot=hooks.playlist_snapshot, changed=hooks.playlist_changed,
            watching=lambda: hooks.interested('playlist_changed', 'manual_playlist_add', 'mixtape_add'),
            library_published=lambda now: onboarding_evidence.library_changed(self, now),
            forgotten=lambda identity: self.youtube.forget(identity))
        self.youtube = YouTubeController(self.playlists, PlaylistMirrorRepo(self),
            require_known_remote=lambda account, remote: self.actions.require_known_remote_outcome(account, remote))
        from yt_playlist.controllers.playlist_backups import PlaylistBackups
        from yt_playlist.repos.playlist_backups import PlaylistBackupsRepo
        from yt_playlist.core.playlist_backup_files import PlaylistBackupFiles
        self.playlist_backups = PlaylistBackups(PlaylistBackupsRepo(self), PlaylistBackupFiles())
        self.audio_vibes = AudioVibes(AudioVibesRepo(self),
            samples,
            self.prepared_content, audio_metadata_files)
        self.search = Search(SearchRepo(self))
        from yt_playlist.controllers.enrichment import Enrichment
        self.enrichment = Enrichment(EnrichmentRepo(self), self.metadata_choices,
            runtime_metadata_files, self.artists,
            enriched=partial(hooks.emit, 'enriched'))
        self.enrichment_reports = EnrichmentReports(EnrichmentReportsRepo(self),
            partial(metadata_runtime_files.read_at,
                    metadata_runtime_files.root_for_database(self._db_path, self._evidence_key)))
        from yt_playlist.controllers.enrichment_state import EnrichmentState
        from yt_playlist.providers.enrichment import load_config
        self.enrichment_state = EnrichmentState(EnrichmentStateRepo(self), self.metadata_choices,
            runtime_metadata_files,
            self.enrichment, lambda: [provider['name'] for provider in load_config(self) if provider['enabled']])
        from yt_playlist.core.maintenance_context import MaintenanceDatabase
        maintenance = MaintenanceDatabase(self.conn, self._lock, self._db_path, lambda: self.activity_paused)
        from yt_playlist.composition.retention_composition import managed_retention
        from yt_playlist.controllers.collection_retention import CollectionRetention
        from yt_playlist.controllers.undo_retention import UndoRetention
        from yt_playlist.core import paths as runtime_paths
        from yt_playlist.repos.collection_retention import CollectionRetentionRepo
        from yt_playlist.repos.undo_retention import UndoRetentionRepo
        self.retention = Retention(maintenance, self.enrichment_state, self.vibe_models, self.embeddings,
            self.musical_profiles, self.vibe_predictions,
            managed_retention(maintenance, getattr(self, '_evidence_source', self)._playback_feedback,
                              self._evidence_key, store=self),
            CollectionRetention(maintenance, CollectionRetentionRepo(maintenance),
                recovery_files.root),
            undo=UndoRetention(UndoRetentionRepo(self), backups_dir=runtime_paths.backups_dir,
                locks_dir=lambda: runtime_paths.data_dir() / 'undo-locks',
                database_identity=self.actions.database_identity))
        self.enrichment_queue = EnrichmentQueue(EnrichmentQueueRepo(self), self.enrichment_state,
            read_snapshot=self.read_snapshot, memoized_read=self.memoized_read,
            read_only=getattr(self, '_read_only', False))
        self.wiki = WikipediaCards(WikiRepo(self))
        self.recommendations = RecommendationPublications(RecommendationPublicationsRepo(self), self.rec_query,
            self.discovery)
        from yt_playlist.controllers.live_taste_groups import LiveTasteGroups
        self.taste_groups = LiveTasteGroups(GroupPreparationRepo(self))
        self.trends = Trends(TrendsRepo(self), self.rec_proposals)
        from yt_playlist.controllers.history import History
        from yt_playlist.controllers.history_maintenance import HistoryMaintenance
        from yt_playlist.repos.repair import HistoryRepairFiles
        history = HistoryRepo(self)
        self.history = History(history, self.artists, HistoryMaintenance(
            history, HistoryRepairFiles(), lambda: self._lock),
            lambda: self.transient_radio_playlists, lambda: self._lock, self.listening_calendar, self.discovery,
            source_files=recovery_files,
            progress=self.onboarding_progress, listened=lambda now: onboarding_evidence.listened(self, now))

