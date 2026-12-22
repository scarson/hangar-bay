# ABOUTME: The version of the item-enrichment logic, stamped on every contract it completes.
# ABOUTME: Imports nothing from the app, so that readers and writers of the stamp can share it.

# Bump to re-queue every contract for re-enrichment after an enrichment-logic fix.
# Runbook for a bump: the resweep of the whole corpus (~80 min of fetching at ~46k
# contracts) spans many runs, because each one stops at its ESI budget. It commits batch
# by batch, so expect a queue depth that falls all along. Contracts never enriched before
# come first, so one listed during the resweep does not wait for it. Deploying mid-resweep
# costs only the batch it interrupts.
ENRICHMENT_VERSION = 2
