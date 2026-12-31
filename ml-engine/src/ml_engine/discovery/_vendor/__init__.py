"""Upstream `ai-detection-spec`, vendored at the ref named in VERSION.

`classify.py` is `bin/classify` verbatim -- the spec's reference matcher, held upstream to
its conformance vectors, which is why it is copied rather than reimplemented: a second
matcher here would be held to nothing. `vectors.json` is those vectors, and this engine's
tests hold its own matcher to them too.

`catalog.json` is the FLOOR, not the source of truth: the catalog document the release
attaches. A Discovery Source Config can carry the catalog that runs, and
`discovery.catalog_channel` can pull a newer one than this; this is what a source with
neither matches with, and nothing older than it runs. `catalog.schema.json` validates
every catalog document before it is read, and `evidence.schema.json` is the row contract
the envelope reads by.

`channel-public-key.pem` is the key a pulled catalog's index must be signed by. A release
older than the channel attaches none, and a tree vendored from one pulls nothing.

Do not edit any of them by hand -- re-vendor with scripts/vendor_ai_detection_spec.py.
"""
