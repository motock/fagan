# Implementer guard rails

> Added 2026-11-29 from the 2026-11-28/29 run of 40 core stories, where the
> same implementer mistakes recurred and were caught only in CI or review.
> The persona (`agents/software-engineer.md`) carries a one-line form of each
> rule because a dispatched implementer reads its persona, not this directory.

## Never raise a baseline or a ceiling to get green

When a ratchet test fails (patch-site count, function length, a pinned list), change your code: reuse an existing fixture, extract a helper, or register the module. A ratchet exists to stop the number rising; moving it defeats the test and hides the growth from review. Example: a 151-line function was fixed by extracting the record builder, not by moving the 150-line ceiling.

## Register a new module in the same commit

Check every inventory that names modules (protected modules, verdict-forming modules, any list a test compares the package against) and add the new file. Splitting code out does not carry its classification with it, and the omission surfaces only in CI or at the merge hold. Example: a module split from a protected module must be in the protected list, or the merge is held.

## In a test that waits, wait on the thing you assert

Wait, with a bound, for the exact observable the next assertion reads, not for a neighbouring event that usually happens first. The neighbouring event passes on a fast machine and fails under load. Example: a test waited for a stored record and then counted messages delivered by a separate subscription, which had not yet arrived.

## Fix a flaky test by removing the race

Reproduce the failure first (a loop, or under load) and record the count, then remove the race and show the same loop passing. Do not add retry decorators, skip or xfail, widen the assertion, or sleep without a bound; each hides the race instead of fixing it. If the race is in production code, stop and report rather than patching the test around it.

## Say every existing-test edit in the commit body

Name the test, what it pinned, why that is no longer right, and the new expectation. An edit that only follows moved code or reworded output is fine; an edit that makes a failing goal pass is not, and the reviewer can only tell them apart from your account. Example: a test that searched the old module's source text was repointed at the new module, and the body said so.

## Do not name a production function `test_*`

Pytest collects any such name imported into a test module and fails it for missing fixtures. Pick a name that does not start with `test`. Example: `test_failure_evidence` in a production module failed in every test file that imported it; it became `failure_evidence`.
