"""Shared YouTube controller for account access, remote playlists and playback.

The store owns mirror coordination. Each player owns its queue delivery state.
Only accounts constructs the provider adapter. SDK and HTTP details stay in
integrations, and the bridge transports one-way commands to the extension.
"""
