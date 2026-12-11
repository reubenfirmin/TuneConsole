"""Recording identity shared by saved playlist reads and mirror projection."""

# An unidentified local recording is a placeholder for its saved file. Once
# that file is identified, follow the file's current recording; otherwise keep
# the saved recording choice. In either case, follow a recording redirect.
def resolved_recording_id_sql(source='s'):
    return f'''CASE
        WHEN origin.identity_key IN ('@local-recording:'||i.recording_reference,
                                     '@musicbrainz-recording:'||i.recording_reference)
             AND {source}.source_type='local'
        THEN COALESCE(current.redirect_recording_id,current.id)
        ELSE COALESCE(origin.redirect_recording_id,origin.id) END'''
