"""BERTScore F1 between two texts.

Stands in for the bert-score package, which the relevance metric used for exactly this:
BERTScore with idf off and no baseline rescaling. The arithmetic follows bert-score
0.3.13: embeddings from the first `num_layers` layers of the model, greedy cosine
matching of tokens in both directions, with [CLS] and [SEP] weighted 0 and every other
token 1. Both texts go through the model as one padded batch, as bert-score sent them,
so the scores match it to within float rounding (1e-7). bert-score's plotting helpers
pulled matplotlib and Pillow into the image; this needs only the model.
"""

import torch
from transformers import AutoModel, AutoTokenizer


class BERTScorer:
    def __init__(self, model_path: str, num_layers: int, device: str | None = None):
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        # Always the fast tokenizer: bert-score adds a prefix space only for the slow
        # GPT-2/RoBERTa tokenizers, so with use_fast=True every model encodes alike.
        self.tokenizer = AutoTokenizer.from_pretrained(model_path, use_fast=True)
        model = AutoModel.from_pretrained(model_path)
        model.eval()
        # The score reads the output of layer `num_layers`, so the layers after it never
        # need to run.
        model.encoder.layer = torch.nn.ModuleList(model.encoder.layer[:num_layers])
        self.model = model.to(self.device)
        self._special_ids = {self.tokenizer.cls_token_id, self.tokenizer.sep_token_id}

    def f1(self, candidate: str, reference: str) -> float | None:
        """BERTScore F1. None when either text is empty, as bert-score failed on empty
        text and the metric reported no score; 0.0 when a text has no tokens the model
        knows."""
        if not candidate.strip() or not reference.strip():
            return None
        (cand_embeddings, cand_weights), (ref_embeddings, ref_weights) = self._embed(
            [candidate, reference],
        )
        if not cand_weights.any() or not ref_weights.any():
            return 0.0
        # Each token is matched to its most similar token on the other side, special
        # tokens included; only the token's own weight leaves [CLS] and [SEP] out.
        similarity = cand_embeddings @ ref_embeddings.T
        best_for_cand = similarity.max(dim=1).values
        best_for_ref = similarity.max(dim=0).values
        precision = (best_for_cand * cand_weights).sum() / cand_weights.sum()
        recall = (best_for_ref * ref_weights).sum() / ref_weights.sum()
        f1 = 2 * precision * recall / (precision + recall)
        return 0.0 if torch.isnan(f1) else float(f1)

    def _embed(self, texts: list[str]) -> list[tuple[torch.Tensor, torch.Tensor]]:
        """Unit-length token embeddings and token weights for each text."""
        encoded = [
            self.tokenizer.encode(
                text.strip(),
                add_special_tokens=True,
                max_length=self.tokenizer.model_max_length,
                truncation=True,
            )
            for text in texts
        ]
        longest = max(len(token_ids) for token_ids in encoded)
        token_ids = torch.full(
            (len(encoded), longest),
            self.tokenizer.pad_token_id,
            dtype=torch.long,
        )
        attention_mask = torch.zeros(len(encoded), longest, dtype=torch.long)
        for row, ids in enumerate(encoded):
            token_ids[row, : len(ids)] = torch.tensor(ids)
            attention_mask[row, : len(ids)] = 1
        with torch.no_grad():
            hidden = self.model(
                token_ids.to(self.device),
                attention_mask=attention_mask.to(self.device),
            )[0]
        embedded = []
        for row, ids in enumerate(encoded):
            states = hidden[row, : len(ids)]
            weights = torch.tensor(
                [0.0 if token_id in self._special_ids else 1.0 for token_id in ids],
                device=states.device,
            )
            embedded.append((states / states.norm(dim=-1, keepdim=True), weights))
        return embedded
