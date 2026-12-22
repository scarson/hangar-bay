# ABOUTME: The version of the item-enrichment logic, stamped on every contract it completes.
# ABOUTME: Imports nothing from the app, so that readers and writers of the stamp can share it.

# Bump to re-queue every contract for re-enrichment after an enrichment-logic fix.
# Runbook for a bump: the resweep of the whole corpus (~80 min of fetching at ~46k
# contracts) spans several runs, because each one stops at its ESI budget and commits what
# it has. Expect a warning per run naming how many contracts are left, and a queue depth
# that falls from run to run. Contracts are taken in the order ESI lists them, oldest
# first, so one listed during the resweep waits its turn. Deploying mid-resweep costs
# only the run it interrupts.
ENRICHMENT_VERSION = 2
