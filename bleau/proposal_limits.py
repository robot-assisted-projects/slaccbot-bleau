"""Allow Pi to finish or report a timeout before either HTTP connection expires."""

PROPOSAL_TIMEOUT = 60 * 60
MODEL_TUNNEL_TIMEOUT = PROPOSAL_TIMEOUT + 30
PROPOSAL_CLIENT_TIMEOUT = PROPOSAL_TIMEOUT + 60
