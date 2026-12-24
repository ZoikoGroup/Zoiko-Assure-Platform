"""Key custody: a signing key is created whole and once, and what no test can require yet.

Not tested, because the expected behaviour is a decision nobody has recorded:
  * telling a replaced 32-byte master key from the original before it is used, and which key one item was captured under
    (both need a key identifier stored with the evidence);
  * replacing a key deliberately: rotation, or a key lost for good; where retired public keys are kept and trusted;
  * the managed key storage of a deployed environment (KMS/HSM), key backup and recovery;
  * the status code and body of a refused download or signature, whether for a damaged object or an unavailable key;
  * how a package signed by a key no longer held is reported;
  * when repeated failures share one incident, and how failed integrity changes an assurance result;
  * a retried upload answered IDEMPOTENCY_CONFLICT because the master key changed (needs the key identifier).

All keys are temporary (key_evidence_support.py). Nothing here commits a damage record or incident."""
from __future__ import annotations

from key_evidence_support import SIGNING, empty_keys, outcome, seen_while_created, split_interleavings  # noqa: F401


# ------------------------------------------------------------------------------------------------ two processes creating
def _create_and_use():
    from app.engines import keys
    outcome(keys.create_signing_key)
    return keys.signer_key_id()


def test_the_signing_key_is_never_visible_half_written(empty_keys):
    seen, final = seen_while_created(empty_keys, SIGNING, _create_and_use)
    assert len(final) == 1 and seen == final, f"(size, digest) seen at the key's path: {sorted(seen)}"


def test_two_processes_creating_the_signing_key_end_with_the_same_key(empty_keys):
    split, steps = split_interleavings(empty_keys, _create_and_use)
    assert steps > 0
    assert split == 0, f"different keys after {split} of {steps} interleavings"
