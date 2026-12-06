from scripts.rehearse_web_release_simulation import (
    simulate_main_impact_classifier,
    simulate_same_sha_main_repeat_from_live_sha,
    simulate_same_sha_new_web_image_refused,
    simulate_web_after_skipped_docs,
)


def test_doc_gap_classifies_and_promotes_through_web_entrypoint():
    _, sha_a, sha_b, sha_docs, sha_c = simulate_main_impact_classifier()
    assert sha_docs != sha_b
    simulate_web_after_skipped_docs(sha_a, sha_b, sha_docs, sha_c)


def test_same_sha_rebuilt_web_image_is_rejected_without_stopping_live_web():
    simulate_same_sha_new_web_image_refused()


def test_main_retry_from_live_sha_is_idempotent_and_explicit_full_remains_available():
    simulate_same_sha_main_repeat_from_live_sha()
