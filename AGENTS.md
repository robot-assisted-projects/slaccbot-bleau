# Slaccbot Bleau changes

For work the owner requests directly on the trusted server, use the local Git
checkout and its configured SSH push URL. Commit as `robot-assistant` and push
to `main` by fast-forward. The GitHub connector shares the Slack bot's account
and does not have the server's deploy key.

Slack requests go through the bot's draft PR workflow. Leave those proposals
for `@fine-fiddle` to approve. Never use the maintenance key to land an
unapproved Slack proposal.
