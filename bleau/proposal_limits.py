"""Shared limits for the bot and Pi workers."""

PROPOSAL_SOURCE_BYTES = 1_000_000
# JSON can encode one control byte as six ASCII bytes. Reserve additional
# room for the paths, request and review comments around the source text.
PROPOSAL_REQUEST_BYTES = 6 * PROPOSAL_SOURCE_BYTES + 512_000

# Allow Pi to finish or report a timeout before either HTTP connection expires.
PROPOSAL_TIMEOUT = 60 * 60
SUPPORT_TIMEOUT = 10 * 60
PROVIDER_GRACE = 30
MODEL_TUNNEL_TIMEOUT = max(PROPOSAL_TIMEOUT, SUPPORT_TIMEOUT) + PROVIDER_GRACE
PROPOSAL_CLIENT_TIMEOUT = PROPOSAL_TIMEOUT + 60
SUPPORT_CLIENT_TIMEOUT = SUPPORT_TIMEOUT + 60
