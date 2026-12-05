from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess


def build_client(cfg, bridge) -> YouTubeMusicAccess:
    return YouTubeMusicAccess.for_bridge(cfg.brand_account_id, bridge)
