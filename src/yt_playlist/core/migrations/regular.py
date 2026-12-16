"""Bounded schema changes after the published v0.1.21 baseline."""
from dataclasses import dataclass
import time
from typing import Callable

from .. import destination_schema
from . import takeout_artist_origins
from . import retire_policy_archive_indexes
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import reuse_objects, reuse_tables
from . import album_description_attempts, enrichment_run_history, home_menu_retirement
from . import device_listening_storage, device_rating_storage, mix_recording_index, mixed_playlist_storage
from . import rebuild_history, recording_neighbor_edges, recording_relationship_storage
from . import steering_event_storage, taste_group_rollout, upload_recording_review_storage
from . import app_playlist_scopes, current_playlists, explicit_local_source_locator, source_locators, vibe_score_storage
from . import radio_recording_queues, vibe_accuracy_revision, vibe_prediction_intervals
from . import live_taste_groups, recommendation_policy_retirement
from . import playlist_version_option_retirement
from . import playlist_occurrence_uniqueness, local_source_cutover
from . import track_genre_consensus, retire_playlist_export, wikidata_prerequisites
from . import playlist_mirror_storage
from . import enrichment_history_consolidation
from . import vibe_heuristic_cutover
from . import provider_outcomes
from . import vibe_confidence
from . import metadata_runtime_cutover
from . import artist_provider_reconciliation
from . import retire_metadata_evidence
from . import action_app_mirror_target, browser_listening_duration, retire_home_menu_controls
from . import local_listening_playlist
from . import vibe_estimate_refresh
from . import discovery_shown_counts
from . import spotify_import_results
from . import onboarding_progress
from . import compact_choice_capture
from . import extension_playlist_requirements
from . import vibe_source_priority
from . import vibe_version_removal
from . import radio_command_retirement
from . import catalog_source_sweep_retirement
from . import source_metadata_checked
from . import compact_metadata_and_relationship_history
from . import query_index_cleanup
from . import metadata_delivery_view_cleanup
from . import action_history_retention
from . import consolidate_schema_triggers, optimize_schema_views, drop_dead_schema_columns
from . import repair_compaction_file_paths, retire_legacy_modes_and_mood_events, retire_native_radio_sessions, simplify_recommendation_publication, slow_sql_indexes, storage_retention_and_trigger_fixes
from . import retire_archive_evidence_view, retire_archive_publications, retire_generic_proposals, retire_group_evidence_views, source_pin_retirement
from . import enrichment_preference_storage, playlist_merge_dismissal_storage
from . import provenance_cutover, runtime_cutover, state_document_storage
from . import retire_recommendation_counters
from . import remove_library_update_triggers
from . import remove_recommendation_input_triggers
from . import remove_playlist_and_playback_refresh_triggers
from . import remove_feedback_write_triggers
from . import remove_artist_credit_triggers
from . import remove_vibe_accuracy_triggers
from . import remove_vibe_evidence_triggers, remove_vibe_link_triggers, remove_album_evidence_triggers
from . import remove_recovery_operation_triggers
from . import remove_recovery_reference_triggers
from . import remove_prepared_input_triggers
from . import remove_native_queue_triggers
from . import remove_sample_embedding_triggers
from . import remove_catalog_refresh_triggers, remove_source_projection_triggers, remove_album_work_triggers
from . import remove_recommendation_publication_guards, remove_embedding_publication_guards
from . import remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers
from . import remove_album_publication_guards, remove_action_recovery_guards, remove_paid_description_guards
from . import remove_artist_credit_guards, remove_mix_choice_guards
from . import local_album_primary, managed_layout, retire_vibe_labels, retire_credit_checkpoint
from . import choice_learning_files, tv_state_files, audio_annotation_files
from . import spotify_record_files
from . import worker_document_files
from . import model_state_files
from . import taste_control_files
from . import action_inventory_files
from . import playlist_undo_files
from . import model_run_files
from . import recipe_selection_files
from . import local_state_files
from . import provider_document_files, playback_document_files
from . import home_demand_files
from . import clicked_selection_files
from . import background_document_files
from . import catalog_redirect_files
from . import listening_event_fields
from . import local_source_files
from . import content_and_exposure
from . import acousticbrainz_score_columns
from . import current_rankings
from . import retire_vibe_intervals
from . import remove_vibe_artist_snapshots
from . import acousticbrainz_classifier_columns
from . import playback_state_cutover
from . import playlist_scope_state_cutover
from . import remove_domain_integrity_guards
from . import recording_alias_index
from . import catalog_credits_and_relationships_cutover
from . import catalog_metadata_storage_cutover
from . import remove_remaining_schema_triggers
from . import discovery_exposure_cutover
from . import enrichment_results_and_musical_sources_cutover
from . import taste_group_and_graduation_cutover
from . import recheck_untyped_youtube_sources
from . import file_receipt_and_publication_cutover
from . import optimize_listening_and_playback_queries
from . import optimize_eligible_listening_evidence
from . import retire_settings_json_and_runtime_state
from . import optimize_charts_panel_indexes
from . import retire_orphan_settings_keys
from . import retire_enrichment_conflict_candidates_placeholder
from . import retire_playlist_item_source_choices
from . import pack_small_files_and_prune_history
from . import individual_rankings
from .runner import Context, RELEASE_VERSION, _release_changes, release_version, validate_version


HISTORY_SQL = ('CREATE TABLE schema_changes (version INTEGER PRIMARY KEY,'
               'name TEXT NOT NULL,applied_at REAL NOT NULL)')
NUMBERED_RETIREMENT_CHANGE = 229


@dataclass(frozen=True)
class Change:
    version: int
    name: str
    apply: Callable | None = None
    validate: Callable | None = None


POST_RELEASE_CHANGES = (
    Change(NUMBERED_RETIREMENT_CHANGE, rebuild_history.NUMBERED_RETIREMENT, rebuild_history.retire_numbered,
           rebuild_history.validate_numbered_retirement),
    Change(230, recording_relationship_storage.NAME, recording_relationship_storage.install,
           recording_relationship_storage.validate),
    Change(231, steering_event_storage.PREVIOUS_NAME, steering_event_storage.retired_change,
           steering_event_storage.retired_change),
    Change(232, steering_event_storage.NAME, steering_event_storage.install, steering_event_storage.validate),
    Change(233, mixed_playlist_storage.NAME, mixed_playlist_storage.install, mixed_playlist_storage.validate),
    Change(234, device_rating_storage.NAME, device_rating_storage.install, device_rating_storage.validate),
    Change(235, device_listening_storage.NAME, device_listening_storage.install, device_listening_storage.validate),
    Change(236, upload_recording_review_storage.NAME, upload_recording_review_storage.install,
           upload_recording_review_storage.validate),
    Change(237, mix_recording_index.NAME, mix_recording_index.install, mix_recording_index.validate),
    Change(238, album_description_attempts.NAME, album_description_attempts.install,
           album_description_attempts.validate),
    Change(239, taste_group_rollout.NAME, taste_group_rollout.install, taste_group_rollout.validate),
    Change(240, home_menu_retirement.NAME, home_menu_retirement.install, home_menu_retirement.validate),
    Change(241, enrichment_run_history.NAME, enrichment_run_history.install, enrichment_run_history.validate),
    Change(242, recording_neighbor_edges.NAME, recording_neighbor_edges.install,
           recording_neighbor_edges.validate),
    Change(243, source_locators.NAME, source_locators.install, source_locators.validate),
    Change(244, current_playlists.NAME, current_playlists.install, current_playlists.validate),
    Change(245, app_playlist_scopes.NAME, app_playlist_scopes.install, app_playlist_scopes.validate),
    Change(246, vibe_score_storage.NAME, vibe_score_storage.install, vibe_score_storage.validate),
    Change(247, explicit_local_source_locator.NAME, explicit_local_source_locator.install,
           explicit_local_source_locator.validate),
    Change(248, radio_recording_queues.NAME, radio_recording_queues.install, radio_recording_queues.validate),
    Change(249, vibe_accuracy_revision.NAME, vibe_accuracy_revision.install, vibe_accuracy_revision.validate),
    Change(250, live_taste_groups.NAME, live_taste_groups.install, live_taste_groups.validate),
    Change(251, recommendation_policy_retirement.NAME, recommendation_policy_retirement.install,
           recommendation_policy_retirement.validate),
    Change(252, playlist_version_option_retirement.NAME, playlist_version_option_retirement.install,
           playlist_version_option_retirement.validate),
    Change(253, retire_group_evidence_views.NAME, retire_group_evidence_views.install,
           retire_group_evidence_views.validate),
    Change(254, source_pin_retirement.NAME, source_pin_retirement.install, source_pin_retirement.validate),
    Change(255, retire_generic_proposals.NAME, retire_generic_proposals.install, retire_generic_proposals.validate),
    Change(256, retire_archive_evidence_view.NAME, retire_archive_evidence_view.install,
           retire_archive_evidence_view.validate),
    Change(257, retire_archive_publications.NAME, retire_archive_publications.install,
           retire_archive_publications.validate),
    Change(258, playlist_occurrence_uniqueness.NAME, playlist_occurrence_uniqueness.install,
           playlist_occurrence_uniqueness.validate),
    Change(259, track_genre_consensus.NAME, track_genre_consensus.install,
           track_genre_consensus.validate),
    Change(260, local_source_cutover.NAME, local_source_cutover.install,
           local_source_cutover.validate),
    Change(261, retire_playlist_export.NAME, retire_playlist_export.install,
           retire_playlist_export.validate),
    Change(262, playlist_mirror_storage.NAME, playlist_mirror_storage.install,
           playlist_mirror_storage.validate),
    Change(263, enrichment_history_consolidation.NAME, enrichment_history_consolidation.install,
           enrichment_history_consolidation.validate),
    Change(264, browser_listening_duration.NAME, browser_listening_duration.install,
           browser_listening_duration.validate),
    Change(265, retire_home_menu_controls.NAME, retire_home_menu_controls.install,
           retire_home_menu_controls.validate),
    Change(266, action_app_mirror_target.NAME, action_app_mirror_target.install,
           action_app_mirror_target.validate),
    Change(267, vibe_prediction_intervals.NAME, vibe_prediction_intervals.install,
           vibe_prediction_intervals.validate),
    Change(268, takeout_artist_origins.NAME, takeout_artist_origins.install,
           takeout_artist_origins.validate),
    Change(269, retire_policy_archive_indexes.NAME, retire_policy_archive_indexes.install,
           retire_policy_archive_indexes.validate),
    Change(270, wikidata_prerequisites.NAME, wikidata_prerequisites.install,
           wikidata_prerequisites.validate),
    Change(271, vibe_heuristic_cutover.NAME, vibe_heuristic_cutover.install,
           vibe_heuristic_cutover.validate),
    Change(272, provider_outcomes.NAME, provider_outcomes.install, provider_outcomes.validate),
    Change(273, vibe_confidence.NAME, vibe_confidence.install, vibe_confidence.validate),
    Change(274, metadata_runtime_cutover.NAME, metadata_runtime_cutover.install,
           metadata_runtime_cutover.validate),
    Change(275, artist_provider_reconciliation.NAME, artist_provider_reconciliation.install,
           artist_provider_reconciliation.validate),
    Change(276, retire_metadata_evidence.NAME, retire_metadata_evidence.install,
           retire_metadata_evidence.validate),
    Change(277, local_listening_playlist.NAME, local_listening_playlist.install,
           local_listening_playlist.validate),
    Change(278, vibe_estimate_refresh.NAME, vibe_estimate_refresh.install,
           vibe_estimate_refresh.validate),
    Change(279, discovery_shown_counts.NAME, discovery_shown_counts.install,
           discovery_shown_counts.validate),
    Change(280, spotify_import_results.NAME, spotify_import_results.install, spotify_import_results.validate),
    Change(281, onboarding_progress.NAME, onboarding_progress.install, onboarding_progress.validate),
    Change(282, compact_choice_capture.NAME, compact_choice_capture.install, compact_choice_capture.validate),
    Change(283, extension_playlist_requirements.NAME, extension_playlist_requirements.install,
           extension_playlist_requirements.validate),
    Change(284, vibe_source_priority.NAME, vibe_source_priority.install, vibe_source_priority.validate),
    Change(285, vibe_version_removal.NAME, vibe_version_removal.install, vibe_version_removal.validate),
    Change(286, radio_command_retirement.NAME, radio_command_retirement.install, radio_command_retirement.validate),
    Change(287, catalog_source_sweep_retirement.NAME, catalog_source_sweep_retirement.install,
           catalog_source_sweep_retirement.validate),
    Change(288, source_metadata_checked.NAME, source_metadata_checked.install, source_metadata_checked.validate),
    Change(289, compact_metadata_and_relationship_history.NAME,
           compact_metadata_and_relationship_history.install,
           compact_metadata_and_relationship_history.validate),
    Change(290, query_index_cleanup.NAME,
           query_index_cleanup.install,
           query_index_cleanup.validate),
    Change(291, metadata_delivery_view_cleanup.NAME,
           metadata_delivery_view_cleanup.install,
           metadata_delivery_view_cleanup.validate),
    Change(292, action_history_retention.NAME,
           action_history_retention.install,
           action_history_retention.validate),
    Change(293, consolidate_schema_triggers.NAME,
           consolidate_schema_triggers.install,
           consolidate_schema_triggers.validate),
    Change(294, optimize_schema_views.NAME,
           optimize_schema_views.install,
           optimize_schema_views.validate),
    Change(295, drop_dead_schema_columns.NAME,
           drop_dead_schema_columns.install,
           drop_dead_schema_columns.validate),
    Change(296, repair_compaction_file_paths.NAME,
           repair_compaction_file_paths.install,
           repair_compaction_file_paths.validate),
    Change(297, slow_sql_indexes.NAME,
           slow_sql_indexes.install,
           slow_sql_indexes.validate),
    Change(298, simplify_recommendation_publication.NAME,
           simplify_recommendation_publication.install,
           simplify_recommendation_publication.validate),
    Change(299, retire_legacy_modes_and_mood_events.NAME,
           retire_legacy_modes_and_mood_events.install,
           retire_legacy_modes_and_mood_events.validate),
    Change(300, retire_native_radio_sessions.NAME,
           retire_native_radio_sessions.install,
           retire_native_radio_sessions.validate),
    Change(301, storage_retention_and_trigger_fixes.NAME,
           storage_retention_and_trigger_fixes.install,
           storage_retention_and_trigger_fixes.validate),
    Change(302, enrichment_preference_storage.NAME,
           enrichment_preference_storage.install, enrichment_preference_storage.validate),
    Change(303, playlist_merge_dismissal_storage.NAME,
           playlist_merge_dismissal_storage.install, playlist_merge_dismissal_storage.validate),
    Change(304, provenance_cutover.NAME, provenance_cutover.install, provenance_cutover.validate),
    Change(305, runtime_cutover.NAME, runtime_cutover.install, runtime_cutover.validate),
    Change(306, state_document_storage.NAME, state_document_storage.install, state_document_storage.validate),
    Change(307, retire_recommendation_counters.NAME, retire_recommendation_counters.install,
           retire_recommendation_counters.validate),
    Change(308, remove_library_update_triggers.NAME, remove_library_update_triggers.install,
           remove_library_update_triggers.validate),
    Change(309, remove_recommendation_input_triggers.NAME, remove_recommendation_input_triggers.install,
           remove_recommendation_input_triggers.validate),
    Change(310, remove_playlist_and_playback_refresh_triggers.NAME, remove_playlist_and_playback_refresh_triggers.install,
           remove_playlist_and_playback_refresh_triggers.validate),
    Change(311, remove_feedback_write_triggers.NAME, remove_feedback_write_triggers.install,
           remove_feedback_write_triggers.validate),
    Change(312, remove_artist_credit_triggers.NAME, remove_artist_credit_triggers.install,
           remove_artist_credit_triggers.validate),
    Change(313, remove_vibe_accuracy_triggers.NAME, remove_vibe_accuracy_triggers.install,
           remove_vibe_accuracy_triggers.validate),
    Change(314, remove_vibe_evidence_triggers.NAME, remove_vibe_evidence_triggers.install,
           remove_vibe_evidence_triggers.validate),
    Change(315, remove_vibe_link_triggers.NAME, remove_vibe_link_triggers.install,
           remove_vibe_link_triggers.validate),
    Change(316, remove_album_evidence_triggers.NAME, remove_album_evidence_triggers.install,
           remove_album_evidence_triggers.validate),
    Change(317, remove_recovery_operation_triggers.NAME, remove_recovery_operation_triggers.install,
           remove_recovery_operation_triggers.validate),
    Change(318, remove_recovery_reference_triggers.NAME, remove_recovery_reference_triggers.install,
           remove_recovery_reference_triggers.validate),
    Change(319, remove_prepared_input_triggers.NAME, remove_prepared_input_triggers.install,
           remove_prepared_input_triggers.validate),
    Change(320, remove_native_queue_triggers.NAME, remove_native_queue_triggers.install,
           remove_native_queue_triggers.validate),
    Change(321, remove_sample_embedding_triggers.NAME, remove_sample_embedding_triggers.install,
           remove_sample_embedding_triggers.validate),
    Change(322, remove_catalog_refresh_triggers.NAME, remove_catalog_refresh_triggers.install,
           remove_catalog_refresh_triggers.validate),
    Change(323, remove_source_projection_triggers.NAME, remove_source_projection_triggers.install,
           remove_source_projection_triggers.validate),
    Change(324, remove_album_work_triggers.NAME, remove_album_work_triggers.install,
           remove_album_work_triggers.validate),
    Change(325, remove_recommendation_publication_guards.NAME, remove_recommendation_publication_guards.install,
           remove_recommendation_publication_guards.validate),
    Change(326, remove_embedding_publication_guards.NAME, remove_embedding_publication_guards.install,
           remove_embedding_publication_guards.validate),
    Change(327, remove_vibe_calculation_guards.NAME, remove_vibe_calculation_guards.install,
           remove_vibe_calculation_guards.validate),
    Change(328, remove_served_impression_triggers.NAME, remove_served_impression_triggers.install,
           remove_served_impression_triggers.validate),
    Change(329, remove_classifier_retirement_triggers.NAME, remove_classifier_retirement_triggers.install,
           remove_classifier_retirement_triggers.validate),
    Change(330, remove_album_publication_guards.NAME, remove_album_publication_guards.install,
           remove_album_publication_guards.validate),
    Change(331, remove_action_recovery_guards.NAME, remove_action_recovery_guards.install,
           remove_action_recovery_guards.validate),
    Change(332, remove_paid_description_guards.NAME, remove_paid_description_guards.install,
           remove_paid_description_guards.validate),
    Change(333, remove_artist_credit_guards.NAME, remove_artist_credit_guards.install,
           remove_artist_credit_guards.validate),
    Change(334, remove_mix_choice_guards.NAME, remove_mix_choice_guards.install,
           remove_mix_choice_guards.validate),
    Change(335, local_album_primary.NAME, local_album_primary.install, local_album_primary.validate),
    Change(336, managed_layout.NAME, managed_layout.install, managed_layout.validate),
    Change(337, managed_layout.CLEANUP, managed_layout.cleanup, managed_layout.validate),
    Change(338, retire_vibe_labels.NAME, retire_vibe_labels.install, retire_vibe_labels.validate),
    Change(339, retire_credit_checkpoint.NAME, retire_credit_checkpoint.install, retire_credit_checkpoint.validate),
    Change(340, choice_learning_files.NAME, choice_learning_files.install, choice_learning_files.validate),
    Change(341, tv_state_files.NAME, tv_state_files.install, tv_state_files.validate),
    Change(342, audio_annotation_files.NAME, audio_annotation_files.install, audio_annotation_files.validate),
    Change(343, spotify_record_files.NAME, spotify_record_files.install, spotify_record_files.validate),
    Change(344, worker_document_files.NAME, worker_document_files.install, worker_document_files.validate),
    Change(345, model_state_files.NAME, model_state_files.install, model_state_files.validate),
    Change(346, taste_control_files.NAME, taste_control_files.install, taste_control_files.validate),
    Change(347, action_inventory_files.NAME, action_inventory_files.install, action_inventory_files.validate),
    Change(348, playlist_undo_files.NAME, playlist_undo_files.install, playlist_undo_files.validate),
    Change(349, model_run_files.NAME, model_run_files.install, model_run_files.validate),
    Change(350, recipe_selection_files.NAME, recipe_selection_files.install, recipe_selection_files.validate),
    Change(351, local_state_files.NAME, local_state_files.install, local_state_files.validate),
    Change(352, provider_document_files.NAME, provider_document_files.install, provider_document_files.validate),
    Change(353, playback_document_files.NAME, playback_document_files.install, playback_document_files.validate),
    Change(354, home_demand_files.NAME, home_demand_files.install, home_demand_files.validate),
    Change(355, clicked_selection_files.NAME, clicked_selection_files.install, clicked_selection_files.validate),
    Change(356, background_document_files.NAME, background_document_files.install, background_document_files.validate),
    Change(357, catalog_redirect_files.NAME, catalog_redirect_files.install, catalog_redirect_files.validate),
    Change(358, listening_event_fields.NAME, listening_event_fields.install, listening_event_fields.validate),
    Change(359, individual_rankings.NAME, individual_rankings.install, individual_rankings.validate),
    Change(360, 'home_session_files', state_document_storage.install_home_sessions,
           state_document_storage.validate_home_sessions),
    Change(361, local_source_files.NAME, local_source_files.install, local_source_files.validate),
    Change(362, content_and_exposure.NAME, content_and_exposure.install, content_and_exposure.validate),
    Change(363, acousticbrainz_score_columns.NAME, acousticbrainz_score_columns.install, acousticbrainz_score_columns.validate),
    Change(364, current_rankings.NAME, current_rankings.install, current_rankings.validate),
    Change(365, retire_vibe_intervals.NAME, retire_vibe_intervals.install, retire_vibe_intervals.validate),
    Change(366, remove_vibe_artist_snapshots.NAME, remove_vibe_artist_snapshots.install, remove_vibe_artist_snapshots.validate),
    Change(367, acousticbrainz_classifier_columns.NAME, acousticbrainz_classifier_columns.install, acousticbrainz_classifier_columns.validate),
    Change(368, playback_state_cutover.NAME, playback_state_cutover.install, playback_state_cutover.validate),
    Change(369, playlist_scope_state_cutover.NAME, playlist_scope_state_cutover.install, playlist_scope_state_cutover.validate),
    Change(370, remove_domain_integrity_guards.NAME, remove_domain_integrity_guards.install, remove_domain_integrity_guards.validate),
    Change(371, recording_alias_index.NAME, recording_alias_index.install, recording_alias_index.validate),
    Change(372, catalog_credits_and_relationships_cutover.NAME, catalog_credits_and_relationships_cutover.install,
           catalog_credits_and_relationships_cutover.validate),
    Change(373, catalog_metadata_storage_cutover.NAME, catalog_metadata_storage_cutover.install,
           catalog_metadata_storage_cutover.validate),
    Change(374, remove_remaining_schema_triggers.NAME, remove_remaining_schema_triggers.install,
           remove_remaining_schema_triggers.validate),
    Change(375, discovery_exposure_cutover.NAME, discovery_exposure_cutover.install,
           discovery_exposure_cutover.validate),
    Change(376, enrichment_results_and_musical_sources_cutover.NAME,
           enrichment_results_and_musical_sources_cutover.install,
           enrichment_results_and_musical_sources_cutover.validate),
    Change(377, taste_group_and_graduation_cutover.NAME,
           taste_group_and_graduation_cutover.install,
           taste_group_and_graduation_cutover.validate),
    Change(378, recheck_untyped_youtube_sources.NAME,
           recheck_untyped_youtube_sources.install,
           recheck_untyped_youtube_sources.validate),
    Change(379, file_receipt_and_publication_cutover.NAME,
           file_receipt_and_publication_cutover.install,
           file_receipt_and_publication_cutover.validate),
    Change(380, optimize_listening_and_playback_queries.NAME,
           optimize_listening_and_playback_queries.install,
           optimize_listening_and_playback_queries.validate),
    Change(381, optimize_eligible_listening_evidence.NAME,
           optimize_eligible_listening_evidence.install,
           optimize_eligible_listening_evidence.validate),
    Change(382, retire_settings_json_and_runtime_state.NAME,
           retire_settings_json_and_runtime_state.install,
           retire_settings_json_and_runtime_state.validate),
    Change(383, optimize_charts_panel_indexes.NAME,
           optimize_charts_panel_indexes.install,
           optimize_charts_panel_indexes.validate),
    Change(384, retire_orphan_settings_keys.NAME,
           retire_orphan_settings_keys.install,
           retire_orphan_settings_keys.validate),
    Change(385, retire_enrichment_conflict_candidates_placeholder.NAME,
           retire_enrichment_conflict_candidates_placeholder.install,
           retire_enrichment_conflict_candidates_placeholder.validate),
    Change(386, retire_playlist_item_source_choices.NAME,
           retire_playlist_item_source_choices.install,
           retire_playlist_item_source_choices.validate),
    Change(387, pack_small_files_and_prune_history.NAME,
           pack_small_files_and_prune_history.install,
           pack_small_files_and_prune_history.validate),
)

CHANGES = tuple(Change(*entry) for entry in destination_schema.release_definition()['regular_history']) + POST_RELEASE_CHANGES


def validate(conn):
    """Check the installed ledger and the applied post-release boundaries."""
    applied = _release_changes(conn)
    if applied < destination_schema.RELEASE_CHANGE:
        raise MigrationError('This database predates the v0.1.21 schema baseline')
    with reuse_objects(conn):
        for change in CHANGES[destination_schema.RELEASE_CHANGE:applied]:
            change.validate(conn)
    return applied


def migrate(conn, *, clock=time.time, prepare_change=None):
    """Apply each pending change in its own transaction."""
    if conn.in_transaction:
        raise MigrationError('Cannot change schema with an outstanding caller transaction')
    files_checked = False
    with reuse_tables(conn) as inspections:
        while True:
            try:
                conn.execute('BEGIN')
                inspections.refresh()
                applied = _release_changes(conn)
                if applied == len(CHANGES):
                    _validate_installed(conn, applied)
                    conn.rollback()
                    return
                if applied < destination_schema.RELEASE_CHANGE:
                    raise MigrationError('This database predates the v0.1.21 schema baseline')
                conn.rollback()
                # Some older changes prepare their input outside the SQL
                # transaction. Normalize files before those readers run.
                if not files_checked and any(c.name == managed_layout.NAME for c in CHANGES[applied:]):
                    from . import plain_files
                    conn.execute('BEGIN IMMEDIATE')
                    if _release_changes(conn) != applied:
                        conn.rollback()
                        continue
                    _validate_installed(conn, applied)
                    plain_files.upgrade(conn)
                    files_checked = True
                    conn.rollback()
                from ..db_revisions import Revisions
                Revisions.unbind(conn)

                change = CHANGES[applied]
                now = clock()
                prepared = prepare_change(change.name, now) if prepare_change is not None else None
                # Rebuilding the metadata evidence owners drops tables that
                # formerly held foreign keys. SQLite requires FK enforcement
                # to be disabled before this transaction, then checked before
                # commit by the migration itself.
                retire_evidence = change.name in (
                    retire_metadata_evidence.NAME,
                    vibe_version_removal.NAME,
                    simplify_recommendation_publication.NAME,
                    retire_legacy_modes_and_mood_events.NAME,
                    file_receipt_and_publication_cutover.NAME,
                )
                if retire_evidence:
                    conn.execute('PRAGMA foreign_keys=OFF')
                conn.execute('BEGIN IMMEDIATE')
                inspections.refresh()
                # A concurrent startup may have advanced the history.
                if _release_changes(conn) != applied:
                    conn.rollback()
                    continue
                _validate_installed(conn, applied)
                change.apply(conn, Context(now, prepared))
                inspections.refresh()
                change.validate(conn)
                conn.execute('INSERT INTO schema_changes VALUES (?,?,?)', (change.version, change.name, now))
                conn.commit()
                if retire_evidence:
                    conn.execute('PRAGMA foreign_keys=ON')
            except BaseException:
                conn.rollback()
                conn.execute('PRAGMA foreign_keys=ON')
                raise


def _validate_installed(conn, applied):
    with reuse_objects(conn):
        if release_version(conn, applied) != RELEASE_VERSION:
            raise MigrationError('Invalid v0.1.21 migration history')
        validate_version(conn, RELEASE_VERSION, foreign_keys=False, data=False)
        validate(conn)
