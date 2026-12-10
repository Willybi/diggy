# C14.c L2 link image — a THIN wrapper over the PROD server image.
#
# The match driver MUST run the REAL server code (workers/yt_tracklist*.py, the
# enrichment searchers + their validators, beatport/ API v4 client) so a line is
# linked under exactly the precision guarantees of the catalog enrichment — zero
# vendoring. The host orchestrator (backfill.py) builds the prod image from the
# ./server context via server/Dockerfile, tags it SERVER_IMAGE, and this file just
# FROMs it. No ML dependency (no essentia). The driver (match_driver.py) is
# bind-mounted at /work at run time, never baked in.
#
# The prod image exposes the code at /app and runs as the unprivileged `diggy`
# user whose ~/.local carries the installed deps — the driver does
# `sys.path.insert(0, "/app")`.
ARG SERVER_IMAGE=diggy-yt-tracklist-server
FROM ${SERVER_IMAGE}
