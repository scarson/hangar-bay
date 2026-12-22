# ABOUTME: The version of the item-enrichment logic, stamped on every contract it completes.
# ABOUTME: Imports nothing from the app, so that readers and writers of the stamp can share it.

# Bump to re-queue every contract for re-enrichment after an enrichment-logic fix.
# Runbook for a bump: the resweep of the whole corpus (~80 min of fetching at ~46k
# contracts) spans many runs, because each one stops at its ESI budget. It commits batch
# by batch, so expect a queue depth that falls all along. Contracts never enriched before
# come first, so one listed during the resweep does not wait for it. Deploying mid-resweep
# costs only the batch it interrupts.
#
# A contract waiting for its next attempt after a failure still waits, for up to a day
# (contracts.next_item_fetch_at). If the bump fixes what made such contracts fail, make them
# due at once after deploying it:
#   UPDATE contracts SET item_fetch_attempts = 0, next_item_fetch_at = NULL
#    WHERE next_item_fetch_at IS NOT NULL;
# Should PostgreSQL end that statement as a deadlock with a running job, run it again.
ENRICHMENT_VERSION = 2
