"""Read predecessor provider fields during metadata upgrade."""


STATE_SOURCE = ("(SELECT s.recording_id,s.provider,f.key field,f.value->>0 delivery_id "
                "FROM enrichment_provider_state s,json_each(s.field_links) f "
                "UNION ALL SELECT recording_id,provider,'artist_credits',credit_delivery_id "
                "FROM enrichment_provider_state WHERE credit_delivery_id IS NOT NULL)")
ATTEMPT_SOURCE = ("(SELECT a.id attempt_id,f.key field,a.delivery_id "
                  "FROM provider_attempts a,json_each(a.field_links) f "
                  "UNION ALL SELECT id,'artist_credits',delivery_id FROM provider_attempts WHERE artist_credits=1)")
