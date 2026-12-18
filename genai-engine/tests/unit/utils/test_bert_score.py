import copy
from unittest.mock import patch

import pytest
import torch
from transformers import DebertaV2Config, DebertaV2Model

from utils.bert_score import BERTScorer

NUM_LAYERS = 2


class FakeTokenizer:
    """Whitespace tokenizer over a fixed vocabulary; words outside it are dropped."""

    pad_token_id, cls_token_id, sep_token_id = 0, 1, 2
    model_max_length = 16
    vocab = {
        w: i for i, w in enumerate("the cat sat on mat a dog ran".split(), start=3)
    }

    def encode(self, text, add_special_tokens, max_length, truncation):
        ids = [self.vocab[w] for w in text.split() if w in self.vocab]
        return [self.cls_token_id, *ids[: max_length - 2], self.sep_token_id]


@pytest.fixture(scope="module")
def full_model():
    """A tiny DeBERTa-v2 with the relevance model's architecture switches, untrained."""
    torch.manual_seed(0)
    config = DebertaV2Config(
        vocab_size=16,
        hidden_size=16,
        num_hidden_layers=3,
        num_attention_heads=2,
        intermediate_size=32,
        max_position_embeddings=32,
        relative_attention=True,
        position_buckets=8,
        norm_rel_ebd="layer_norm",
        share_att_key=True,
        pos_att_type="p2c|c2p",
        conv_kernel_size=3,
        conv_act="gelu",
        position_biased_input=False,
        type_vocab_size=0,
        pad_token_id=0,
    )
    return DebertaV2Model(config).eval()


@pytest.fixture
def scorer(full_model):
    with (
        patch(
            "utils.bert_score.AutoModel.from_pretrained",
            return_value=copy.deepcopy(full_model),
        ),
        patch(
            "utils.bert_score.AutoTokenizer.from_pretrained",
            return_value=FakeTokenizer(),
        ),
    ):
        return BERTScorer("unused", num_layers=NUM_LAYERS, device="cpu")


def greedy_f1_by_hand(full_model, candidate: str, reference: str) -> float:
    """BERTScore F1 the long way: each text through the full model on its own, the
    output of layer NUM_LAYERS, and token-by-token greedy matching. [CLS] and [SEP] are
    match targets but carry no weight of their own."""
    tokenizer = FakeTokenizer()

    def embed(text):
        ids = tokenizer.encode(text, True, tokenizer.model_max_length, True)
        with torch.no_grad():
            out = full_model(torch.tensor([ids]), output_hidden_states=True)
        states = out.hidden_states[NUM_LAYERS][0]
        return ids, [s / s.norm() for s in states]

    def directional(ids, own, other):
        scored = [
            max(float(o @ t) for t in other)
            for token_id, o in zip(ids, own)
            if token_id not in (tokenizer.cls_token_id, tokenizer.sep_token_id)
        ]
        return sum(scored) / len(scored)

    cand_ids, cand = embed(candidate)
    ref_ids, ref = embed(reference)
    precision = directional(cand_ids, cand, ref)
    recall = directional(ref_ids, ref, cand)
    return 2 * precision * recall / (precision + recall)


@pytest.mark.unit_tests
def test_keeps_only_the_layers_the_score_reads(scorer):
    assert len(scorer.model.encoder.layer) == NUM_LAYERS


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "candidate, reference",
    [
        ("the cat sat on the mat", "a dog ran"),
        ("a dog ran", "the cat sat on the mat"),
        ("the cat", "the cat sat"),
    ],
)
def test_matches_greedy_matching_by_hand(scorer, full_model, candidate, reference):
    # The shorter text is padded in the batch; padding must not change its embeddings.
    assert scorer.f1(candidate=candidate, reference=reference) == pytest.approx(
        greedy_f1_by_hand(full_model, candidate, reference),
        abs=1e-5,
    )


@pytest.mark.unit_tests
def test_identical_texts_score_one(scorer):
    assert scorer.f1(candidate="the cat sat", reference="the cat sat") == pytest.approx(
        1.0,
        abs=1e-5,
    )


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "candidate, reference",
    [("", "the cat"), ("the cat", ""), ("   ", "the cat"), ("the cat", "\n")],
)
def test_empty_text_has_no_score(scorer, candidate, reference):
    assert scorer.f1(candidate=candidate, reference=reference) is None


@pytest.mark.unit_tests
def test_text_with_no_known_tokens_scores_zero(scorer):
    assert scorer.f1(candidate="???", reference="the cat") == 0.0
    assert scorer.f1(candidate="the cat", reference="???") == 0.0
